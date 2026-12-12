"""运单标记语言（XML 方言）的构造、规范化摘要与流切分工具。

运单报文示例（UTF-8）::

    <waybill id="W0001" shipment="S77" tempLimit="8.0" maxTemp="6.5">
      <batch lot="L-1" maxTemp="7.2"><drug>重组人&amp;干扰素 α-2b 注射液 &#8470;1</drug></batch>
      <batch lot="L-2" maxTemp="5.1"><drug>灭活疫苗（Vero 细胞）&#174;</drug></batch>
      <audit count="2" digest="sha256hex..."/>
    </waybill>

规范化摘要对 *解析后* 的批号字段做确定性拼接后取 SHA-256，因此无论原文使用
何种合法字符实体或空白排版，整文件解析与增量事件解析算出的摘要必须一致。
"""

from __future__ import annotations

import hashlib
from typing import Iterable, List, Mapping, Sequence

from xml.sax.saxutils import escape as _xml_escape

OPEN = b"<waybill"
CLOSE = b"</waybill>"


def _attr_escape(value: str) -> str:
    return _xml_escape(value, entities={'"': "&quot;", "'": "&apos;"})


def canonical_digest(batches: Sequence[Mapping[str, object]]) -> str:
    """对批号节点序列做规范化哈希（与排版、实体写法无关）。"""
    h = hashlib.sha256()
    parts = []
    for b in batches:
        parts.extend(
            (
                str(b["drug"]).encode("utf-8"),
                b"\x1f",
                str(b["lot"]).encode("utf-8"),
                b"\x1f",
                f"{float(b['temp']):.2f}".encode("ascii"),
                b"\x1e",
            )
        )
    parts.append(f"COUNT={len(batches)}".encode("ascii"))
    h.update(b"".join(parts))
    return h.hexdigest()


def build_waybill(
    waybill_id: str,
    shipment_id: str,
    batches: Sequence[Mapping[str, object]],
    temp_limit: float,
    max_temp: float,
    *,
    forged_digest: bool = False,
) -> bytes:
    """构造一份格式良好的运单报文（UTF-8 字节）。

    forged_digest=True 时尾部摘要被替换为伪造值，但报文仍格式良好，
    用于模拟“摘要遭篡改的伪单”。
    """
    lines: List[str] = []
    lines.append(
        f'<waybill id="{_attr_escape(waybill_id)}" '
        f'shipment="{_attr_escape(shipment_id)}" '
        f'tempLimit="{float(temp_limit):.2f}" maxTemp="{float(max_temp):.2f}">'
    )
    for b in batches:
        drug = _xml_escape(str(b["drug"]))
        lot = _attr_escape(str(b["lot"]))
        lines.append(
            f'  <batch lot="{lot}" maxTemp="{float(b["temp"]):.2f}">'
            f"<drug>{drug}</drug></batch>"
        )
    digest = "0" * 64 if forged_digest else canonical_digest(batches)
    lines.append(f'  <audit count="{len(batches)}" digest="{digest}"/>')
    lines.append("</waybill>")
    return "\n".join(lines).encode("utf-8")


def tamper_waybill(raw: bytes, rng) -> bytes:
    """把一份合法运单改成伪单：随机选择篡改方式。

    - "digest": 改写尾部 digest（报文仍格式良好，摘要核账失败）
    - "count" : 改写尾账批次数（计数核账失败）
    - "garbage": 在运单中间注入非法字节（解析失败，须重同步）
    """
    mode = rng.choice(["digest", "count", "garbage"])
    if mode == "digest":
        head, sep, tail = raw.rpartition(b'digest="')
        fake = f"{rng.randrange(16 ** 64):064x}".encode("ascii")
        return head + sep + fake + tail[64:]
    if mode == "count":
        head, sep, tail = raw.rpartition(b'count="')
        n = int(tail[: tail.index(b'"')])
        return head + sep + str(n + 1).encode("ascii") + tail[len(str(n)):]
    # garbage：在起始标签之后插入一段无法解析的字节
    cut = len(OPEN) + rng.randrange(0, max(1, len(raw) - len(OPEN) - len(CLOSE)))
    return raw[:cut] + b"\x01\xff@@garbled@@" + raw[cut:]


def truncate_stream(data: bytes, rng) -> bytes:
    """在通道中随机位置截断，模拟半途断流（保证至少切掉闭合标签）。"""
    keep = rng.randrange(1, max(2, len(data) - len(CLOSE) + 1))
    return data[:keep]


def chop_stream(data: bytes, sizes: Iterable[int]) -> List[bytes]:
    """按给定片长序列切片，允许零长哑包；末尾不足按实际长度。"""
    chunks: List[bytes] = []
    pos = 0
    for size in sizes:
        if size == 0:
            chunks.append(b"")
            continue
        chunks.append(data[pos : pos + size])
        pos += size
        if pos >= len(data):
            break
    if pos < len(data):
        chunks.append(data[pos:])
    return [c for c in chunks if c != b"__DROP__"]


def slow_chunks(data: bytes) -> List[bytes]:
    """单字节慢推（含开头与中间的零长哑包）。"""
    chunks: List[bytes] = [b"", b""]
    chunks.extend(bytes([b]) for b in data)
    chunks.append(b"")
    return chunks


def random_chunks(data: bytes, rng, max_size: int = 512) -> List[bytes]:
    """随机切点切片，刻意制造劈开属性引号 / 实体 / 多字节中文的情形。"""
    chunks: List[bytes] = []
    pos = 0
    while pos < len(data):
        size = rng.randrange(1, max_size + 1)
        chunks.append(data[pos : pos + size])
        pos += size
        if rng.random() < 0.05:  # 随机塞入零长哑包
            chunks.append(b"")
    return chunks
