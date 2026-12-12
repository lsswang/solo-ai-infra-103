"""方案 B：推模式增量事件解析器（基于标准库 xml.parsers.expat）。

与方案 A 不同，这里不构筑整棵节点树：每收到一个 ``batch`` 结束事件就把该
批号落入隔离暂存并增量更新 SHA-256；``</waybill>`` 闭合时用尾账的批次数
与摘要做双吻合校验，通过才交付上层原子提交。

expat 自身负责字符实体还原（含数字字符引用与中文 UTF-8 解码），因此增量
事件流算出的规范化摘要与整文件树形解析完全一致。运单边界仍由字节级状态
机框定（与方案 A 同一实现），每框出一帧就新建一个推模式会话，按字节到达
节奏分多次 ``Parse(data, False)`` 增量喂入；解析或核账失败立即报废会话、
回滚暂存，由状态机重同步到下一合法运单。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Dict, List, Optional

import xml.parsers.expat as expat_mod

from .framer import WaybillFramer
from .tree_audit import AuditError


class _PushSession:
    """单份运单的增量解析会话；闭合或出错即销毁，暂存绝不跨单残留。"""

    def __init__(self) -> None:
        self.parser = expat_mod.ParserCreate(namespace_separator=None)
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        self.parser.CharacterDataHandler = self._data
        self.header: Dict[str, str] = {}
        self.staged: List[Dict[str, Any]] = []
        self._hasher = hashlib.sha256()
        self._cur_batch: Optional[Dict[str, Any]] = None
        self._drug_parts: List[str] = []
        self._in_drug = False
        self.audit_count: Optional[int] = None
        self.audit_digest: Optional[str] = None

    def feed(self, data: bytes) -> None:
        """增量喂入；跨调用保持解析器状态（可劈开任意标签/实体/多字节）。"""
        self.parser.Parse(data, False)

    def close(self) -> None:
        self.parser.Parse(b"", True)

    def _start(self, name: str, attrs: Dict[str, str]) -> None:
        if name == "waybill":
            if not self.header:
                self.header = dict(attrs)
        elif name == "batch":
            if self._cur_batch is not None:
                raise AuditError("nested <batch>")
            self._cur_batch = {
                "lot": attrs.get("lot"),
                "temp": attrs.get("maxTemp"),
            }
        elif name == "drug":
            if self._cur_batch is None:
                raise AuditError("<drug> outside <batch>")
            self._in_drug = True
            self._drug_parts = []
        elif name == "audit":
            if self.audit_count is not None:
                raise AuditError("duplicate <audit>")
            try:
                self.audit_count = int(attrs["count"])
            except (KeyError, TypeError, ValueError) as exc:
                raise AuditError("bad audit count") from exc
            self.audit_digest = attrs.get("digest")
        else:
            raise AuditError(f"unexpected element <{name}>")

    def _data(self, text: str) -> None:
        # expat 可能把一段文本拆成多次回调，累积即可；空白只在 drug 内收集
        if self._in_drug:
            self._drug_parts.append(text)

    def _end(self, name: str) -> None:
        if name == "drug":
            self._in_drug = False
        elif name == "batch":
            if self._cur_batch is None:
                raise AuditError("stray </batch>")
            drug = "".join(self._drug_parts)
            lot = self._cur_batch["lot"]
            raw_temp = self._cur_batch["temp"]
            if lot is None or raw_temp is None or drug == "":
                raise AuditError("batch missing lot/maxTemp/drug")
            try:
                temp = float(raw_temp)
            except ValueError as exc:
                raise AuditError("bad batch maxTemp") from exc
            record = {"lot": lot, "temp": temp, "drug": drug}
            self.staged.append(record)  # 隔离暂存
            # 增量摘要：与 canonical_digest 的字节布局逐字节对齐
            h = self._hasher
            h.update(drug.encode("utf-8"))
            h.update(b"\x1f")
            h.update(lot.encode("utf-8"))
            h.update(b"\x1f")
            h.update(f"{temp:.2f}".encode("ascii"))
            h.update(b"\x1e")
            self._cur_batch = None
            self._drug_parts = []

    def finish(self) -> Dict[str, Any]:
        for key in ("id", "shipment", "tempLimit", "maxTemp"):
            if key not in self.header:
                raise AuditError(f"waybill missing {key}")
        if self.audit_count is None or self.audit_digest is None:
            raise AuditError("missing <audit> tail tag")
        if self.audit_count != len(self.staged):
            raise AuditError(
                f"count mismatch: tail={self.audit_count} "
                f"actual={len(self.staged)}"
            )
        self._hasher.update(f"COUNT={len(self.staged)}".encode("ascii"))
        if self._hasher.hexdigest() != self.audit_digest.strip().lower():
            raise AuditError("digest mismatch: tail audit digest is forged or stale")
        try:
            temp_limit = float(self.header["tempLimit"])
            max_temp = float(self.header["maxTemp"])
        except ValueError as exc:
            raise AuditError("bad header numeric") from exc
        return {
            "waybill_id": self.header["id"],
            "shipment_id": self.header["shipment"],
            "temp_limit": temp_limit,
            "max_temp": max_temp,
            "batches": tuple(
                (b["lot"], b["temp"], b["drug"]) for b in self.staged
            ),
            "digest": self._hasher.hexdigest(),
        }


class PushStreamReader:
    """字节流 → 边界状态机 → 推模式会话（增量事件、不建树）。"""

    def __init__(self) -> None:
        self._framer = WaybillFramer()
        self._session: Optional[_PushSession] = None
        self.rollbacks = 0
        self.committed = 0
        self.framing_ns = 0
        self.audit_ns = 0
        # 性能模式整帧一次 Parse；测试可置 True 强制细粒度增量推送，
        # 专门覆盖跨片实体/多字节/属性劈开的增量代码路径
        self.fine_grained = False

    @property
    def resyncs(self) -> int:
        return self._framer.resyncs

    def feed(self, chunk: bytes) -> List[Dict[str, Any]]:
        if not chunk:  # 零长哑包无副作用
            return []
        out: List[Dict[str, Any]] = []
        t0 = time.perf_counter_ns()
        frames = self._framer.feed(chunk)
        t1 = time.perf_counter_ns()
        self.framing_ns += t1 - t0
        for frame in frames:
            session = _PushSession()
            self._session = session
            try:
                if self.fine_grained:
                    # 逐片增量推送，强制走跨片实体/多字节/属性劈开路径
                    step = max(1, len(frame) // 7)
                    pos = 0
                    while pos < len(frame):
                        session.feed(frame[pos : pos + step])
                        pos += step
                else:
                    session.feed(frame)  # expat 内部仍是增量事件回调
                session.close()
                record = session.finish()
            except (expat_mod.ExpatError, AuditError, UnicodeError):
                # 干净回滚：暂存批次随会话对象回收，零数据外泄
                self._session = None
                self.rollbacks += 1
                continue
            self._session = None
            self.committed += 1
            out.append(record)
        t2 = time.perf_counter_ns()
        self.audit_ns += t2 - t1
        return out

    def eof(self) -> None:
        """断流：未闭合片段由 framer 丢弃，活动会话整体回滚。"""
        if self._session is not None:
            self._session = None
            self.rollbacks += 1
        self._framer.eof()
