"""方案 A 第一程：流式边界状态机。

在原始字节流上框定 ``<waybill ...>`` 与 ``</waybill>`` 之间的完整运单切片。
只负责边界与重同步，不做任何 XML 语义判断——完整切片交由标准树形解析器
核账，残缺片段在断流/重置时整体丢弃，绝不提前暴露任何批号。

缓冲采用“读位置游标 + 周期性压缩”，避免对大字节流反复做
``del bytearray[:n]`` 的 O(n²) 头部搬运。
"""

from __future__ import annotations

from typing import List

from .markup import CLOSE, OPEN

_COMPRESS_AT = 1 << 20  # 已消费字节超过 1 MiB 才压缩一次缓冲


def _is_name_boundary(b: int) -> bool:
    """waybill 元素名后的合法边界（空白、'/'、'>'），排除 <waybillx 误配。"""
    return b in (0x20, 0x09, 0x0A, 0x0D, 0x2F, 0x3E)


def _longest_prefix_suffix(buf: bytes, marker: bytes) -> int:
    """返回 buf 末尾中、同时是 marker 前缀的最长字节数（跨片不丢边界）。"""
    limit = min(len(buf), len(marker) - 1)
    for k in range(limit, 0, -1):
        if marker[:k] == buf[-k:]:
            return k
    return 0


class WaybillFramer:
    """在零乱字节流上框定完整 waybill 切片。

    用法::

        framer = WaybillFramer()
        for chunk in chunks:
            for frame in framer.feed(chunk):
                ...  # frame 为一份完整运单的原始字节
        framer.eof()  # 丢弃未闭合的残缺运单（零早泄）
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pos = 0          # 已消费到的读位置
        self._inside = False
        self.frames_emitted = 0
        self.resyncs = 0
        self.truncated = 0

    def _view(self) -> bytearray:
        return self._buf[self._pos:]

    def _find(self, marker: bytes, start: int = 0) -> int:
        """相对当前视图的查找，返回视图内下标，找不到为 -1。"""
        idx = self._buf.find(marker, self._pos + start)
        return idx - self._pos if idx >= 0 else -1

    def _consume(self, view_len: int) -> None:
        self._pos += view_len
        if self._pos >= _COMPRESS_AT:
            del self._buf[: self._pos]
            self._pos = 0

    def feed(self, chunk: bytes) -> List[bytes]:
        if not chunk:  # 零长哑包：状态机必须无副作用
            return []
        self._buf.extend(chunk)
        out: List[bytes] = []
        while True:
            view = self._view()
            if not self._inside:
                idx = view.find(OPEN)
                if idx < 0:
                    keep = _longest_prefix_suffix(bytes(view), OPEN)
                    self._consume(len(view) - keep)
                    return out
                after = idx + len(OPEN)
                if after < len(view) and not _is_name_boundary(view[after]):
                    # 伪起始标签（如 <waybillz），跳过该 '<' 继续找
                    self._consume(idx + 1)
                    self.resyncs += 1
                    continue
                if idx:
                    self._consume(idx)  # 丢弃运单间垃圾并重同步
                    self.resyncs += 1
                self._inside = True
                view = self._view()
            # 运单内部：闭合标签与“嵌套起始标签”谁先出现
            end = view.find(CLOSE)
            nested = view.find(OPEN, len(OPEN))
            if nested >= 0 and (end < 0 or nested < end):
                after = nested + len(OPEN)
                if after < len(view) and not _is_name_boundary(view[after]):
                    self._consume(nested + 1)
                    self.resyncs += 1
                    continue
                # 前一运单残缺未闭合：丢弃其暂存字节，从新起始标签重同步。
                # 合法报文不允许嵌套 waybill，故帧内出现 OPEN 必为损坏信号。
                self._consume(nested)
                self.resyncs += 1
                self.truncated += 1
                continue
            if end < 0:
                return out  # 整段都是在途运单内容，全部保留
            close_end = end + len(CLOSE)
            frame = bytes(view[:close_end])
            self._consume(close_end)
            self._inside = False
            self.frames_emitted += 1
            out.append(frame)

    def eof(self) -> None:
        """通道断开：未闭合的暂存片段整体丢弃，不计入任何下游。"""
        had = self._inside and len(self._view()) > 0
        self._buf.clear()
        self._pos = 0
        self._inside = False
        if had:
            self.resyncs += 1
            self.truncated += 1
