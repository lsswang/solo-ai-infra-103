"""防半单早泄的流式嵌套运单校验器（统一入口，两路实现可切换）。

- mode="tree"：边界状态机框定完整切片 → ElementTree 整单建树核账（方案 A）
- mode="push"：expat 推模式增量事件、流式累加摘要、不建树（方案 B）

共同保证：
1. 批号只存在于单票运单专属的隔离暂存作用域，尾账“批次数 + 规范化摘要”
   双吻合之前，下游拿不到任何该单数据；
2. 残缺/伪单干净回滚、零早泄，并立即重同步到下一合法运单；
3. 按运单号幂等：重叠重传的同一运单只收口一次；同号内容冲突则拒收；
4. 与整文件一次性读入解析的落账集合完全一致。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .framer import WaybillFramer
from .markup import CLOSE, OPEN
from .push_audit import PushStreamReader
from .tree_audit import AuditError, audit_frame


@dataclass
class ValidationCounters:
    accepted: int = 0
    rejected: int = 0          # 伪单（结构/计数/摘要不符）
    truncated: int = 0         # 断流时未闭合的残缺运单
    duplicate_retransmit: int = 0
    conflict_rejected: int = 0
    resyncs: int = 0
    framing_ns: int = 0
    audit_ns: int = 0
    wall_ns: int = 0

    def as_dict(self) -> Dict[str, int]:
        return {
            "accepted": self.accepted,
            "rejected": self.rejected,
            "truncated": self.truncated,
            "duplicate_retransmit": self.duplicate_retransmit,
            "conflict_rejected": self.conflict_rejected,
            "resyncs": self.resyncs,
            "framing_ms": self.framing_ns / 1e6,
            "audit_ms": self.audit_ns / 1e6,
        }


class StreamValidator:
    def __init__(self, mode: str = "tree") -> None:
        if mode not in ("tree", "push"):
            raise ValueError("mode must be 'tree' or 'push'")
        self.mode = mode
        self._framer = WaybillFramer()
        self._push = PushStreamReader() if mode == "push" else None
        self.counters = ValidationCounters()
        # 已落账运单：waybill_id -> 不可变记录（幂等收口依据）
        self._ledger: Dict[str, Dict[str, Any]] = {}

    @property
    def ledger(self) -> Dict[str, Dict[str, Any]]:
        return self._ledger

    def _commit(self, record: Dict[str, Any]) -> str:
        """原子提交：同号幂等、同号冲突拒收。返回处置结果。"""
        wid = record["waybill_id"]
        prior = self._ledger.get(wid)
        if prior is not None:
            if prior["digest"] == record["digest"] and prior["batches"] == record["batches"]:
                self.counters.duplicate_retransmit += 1
                return "duplicate"
            self.counters.conflict_rejected += 1  # 同号不同内容：绝不覆盖
            return "conflict"
        self._ledger[wid] = record
        self.counters.accepted += 1
        return "accepted"

    def feed(self, chunk: bytes) -> List[Dict[str, Any]]:
        """喂入任意大小的字节片（含零长哑包），返回本次新原子提交的记录。"""
        if not chunk:
            return []
        newly_committed: List[Dict[str, Any]] = []
        t_wall0 = time.perf_counter_ns()
        if self.mode == "tree":
            t0 = time.perf_counter_ns()
            frames = self._framer.feed(chunk)
            t1 = time.perf_counter_ns()
            self.counters.framing_ns += t1 - t0
            for frame in frames:
                try:
                    record = audit_frame(frame)
                except AuditError:
                    self.counters.rejected += 1
                    continue
                verdict = self._commit(record)
                if verdict == "accepted":
                    newly_committed.append(record)
            t2 = time.perf_counter_ns()
            self.counters.audit_ns += t2 - t1
        else:
            assert self._push is not None
            records = self._push.feed(chunk)
            self.counters.framing_ns = self._push.framing_ns
            self.counters.audit_ns = self._push.audit_ns
            self.counters.rejected = self._push.rollbacks
            for record in records:
                verdict = self._commit(record)
                if verdict == "accepted":
                    newly_committed.append(record)
        self.counters.wall_ns += time.perf_counter_ns() - t_wall0
        return newly_committed

    def eof(self) -> None:
        """连接断开：丢弃一切未闭合暂存，统计残缺单数。"""
        if self.mode == "tree":
            self._framer.eof()
            self.counters.truncated = self._framer.truncated
            self.counters.resyncs = self._framer.resyncs
        else:
            assert self._push is not None
            had_session = self._push._session is not None
            self._push.eof()
            if had_session:
                self.counters.truncated += 1
            self.counters.truncated = max(
                self.counters.truncated, self._push._framer.truncated
            )
            self.counters.rollbacks = self._push.rollbacks
            self.counters.resyncs = self._push.resyncs

    # ---- 整文件参照实现：校验流式结果必须与之逐单对齐 ----
    @staticmethod
    def reference_parse(blob: bytes) -> Dict[str, Dict[str, Any]]:
        """整文件一次性读入 + 逐帧树形核账，作为落账集合的黄金参照。

        在不可变 bytes 上按与流式状态机相同的边界规则切帧（含“帧内嵌套
        起始标签即残缺、就地重同步”），再逐帧核账。
        """
        ledger: Dict[str, Dict[str, Any]] = {}
        pos = 0
        n = len(blob)

        def boundary_ok(idx_open: int) -> bool:
            after = idx_open + len(OPEN)
            return after >= n or blob[after] in (0x20, 0x09, 0x0A, 0x0D, 0x2F, 0x3E)

        while pos < n:
            start = blob.find(OPEN, pos)
            while start >= 0 and not boundary_ok(start):
                pos = start + 1
                start = blob.find(OPEN, pos)
            if start < 0:
                break
            search = start + len(OPEN)
            while True:
                close = blob.find(CLOSE, search)
                nested = blob.find(OPEN, search)
                while nested >= 0 and not boundary_ok(nested):
                    nested = blob.find(OPEN, nested + 1)
                if nested >= 0 and (close < 0 or nested < close):
                    # 残缺运单：丢弃前段，从嵌套起始标签重同步
                    start, search = nested, nested + len(OPEN)
                    continue
                break
            if close < 0:
                break  # 末尾残缺半单丢弃
            frame = blob[start : close + len(CLOSE)]
            pos = close + len(CLOSE)
            try:
                rec = audit_frame(frame)
            except AuditError:
                continue
            ledger.setdefault(rec["waybill_id"], rec)
        return ledger
