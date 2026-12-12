"""旧法缺陷复原：扫到药品批号起始标签就立刻入库放行。

这是被淘汰的口岸接入做法——不等运单闭合、不核尾账摘要。本类仅用于
验收第一关的对照演示：残缺半单 / 篡改伪单中的批号会被它提前外泄，
而 :class:`~coldchain.validator.StreamValidator` 在同样输入下零早泄。
"""

from __future__ import annotations

from typing import Any, Dict, List

from .markup import OPEN

_BATCH_OPEN = b"<batch"


class LegacyIngestor:
    """见 <batch> 即入库的草率接入器（故意保留缺陷，仅作对照）。"""

    def __init__(self) -> None:
        self.leaked: List[Dict[str, Any]] = []
        self._buf = bytearray()
        self._waybill_no = 0

    def feed(self, chunk: bytes) -> List[Dict[str, Any]]:
        if not chunk:
            return []
        self._buf.extend(chunk)
        leaked_now: List[Dict[str, Any]] = []
        while True:
            wi = self._buf.find(OPEN)
            bi = self._buf.find(_BATCH_OPEN)
            if bi < 0:
                keep = min(len(_BATCH_OPEN) - 1, len(self._buf))
                del self._buf[: len(self._buf) - keep]
                return leaked_now
            if wi >= 0 and wi < bi:
                self._waybill_no += 1
            # 缺陷点：起始标签一出现即登记，不等待闭合与尾账核平
            record = {
                "waybill_seq": self._waybill_no,
                "lot_hint": self._extract_lot(bi),
                "premature": True,
            }
            self.leaked.append(record)
            leaked_now.append(record)
            del self._buf[: bi + len(_BATCH_OPEN)]

    def _extract_lot(self, batch_idx: int) -> str:
        window = bytes(self._buf[batch_idx : batch_idx + 128])
        key = b'lot="'
        at = window.find(key)
        if at < 0:
            return "<unknown>"
        rest = window[at + len(key) :]
        end = rest.find(b'"')
        if end < 0:  # 属性引号正好被劈开：旧法连半条属性都先记上
            return rest.decode("utf-8", errors="replace")
        return rest[:end].decode("utf-8", errors="replace")

    def eof(self) -> None:
        self._buf.clear()
