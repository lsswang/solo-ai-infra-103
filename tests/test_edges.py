"""边界与异常输入补充测试。"""

import random

import pytest

from coldchain import StreamValidator
from coldchain.markup import build_waybill, slow_chunks
from coldchain.framer import WaybillFramer
from tests.factories import make_waybill


@pytest.mark.parametrize("mode", ["tree", "push"])
def test_garbage_between_waybills_resyncs(mode):
    rng = random.Random(101)
    wb1 = make_waybill(rng, 1)
    wb2 = make_waybill(rng, 2)
    blob = wb1 + b"\x00\xff noisy-link-bytes <notatag> " + wb2
    v = StreamValidator(mode=mode)
    for c in slow_chunks(blob):
        v.feed(c)
    v.eof()
    assert set(v.ledger) == {"W000001", "W000002"}
    # 垃圾字节被干净跳过，未产生任何误收单
    assert v.counters.accepted == 2


def test_framer_rejects_lookalike_start_tag():
    # <waybillx ...> 不是合法起始标签，必须跳过而非误开帧
    framer = WaybillFramer()
    decoy = b"<waybillx id='fake'><drug>x</drug></waybillx>"
    real = build_waybill("W1", "S1", [{"lot": "L1", "temp": 3.0, "drug": "药"}], 8.0, 5.0)
    frames = framer.feed(decoy + real)
    framer.eof()
    assert len(frames) == 1
    assert frames[0] == real


@pytest.mark.parametrize("mode", ["tree", "push"])
def test_split_exactly_on_attribute_quote(mode):
    rng = random.Random(202)
    wb = make_waybill(rng, 7)
    # 找到第一处 lot=" 的引号位置，逐字节切到该点两侧
    needle = b'lot="'
    cut = wb.index(needle) + len(needle)
    v = StreamValidator(mode=mode)
    v.feed(wb[: cut - 1])   # 引号左半
    v.feed(b"")             # 零长哑包
    v.feed(wb[cut - 1 :])   # 引号右半
    v.eof()
    assert set(v.ledger) == {"W000007"}


@pytest.mark.parametrize("mode", ["tree", "push"])
def test_split_inside_numeric_entity_and_multibyte(mode):
    # 药名内含 &#8470; 实体与中文三字节字符
    wb = build_waybill(
        "W9", "S9",
        [{"lot": "L9", "temp": 4.4, "drug": "重组人干扰素 &#8470;1 注射液"}],
        8.0, 5.0,
    )
    ref = StreamValidator.reference_parse(wb)
    for cut in range(1, len(wb)):
        v = StreamValidator(mode=mode)
        v.feed(wb[:cut])
        v.feed(wb[cut:])
        v.eof()
        assert v.ledger == ref, f"切点 {cut} 落账不一致"


def test_empty_feed_chains_have_no_effect():
    f = WaybillFramer()
    assert f.feed(b"") == []
    assert f.resyncs == 0 and f.truncated == 0
    v = StreamValidator(mode="tree")
    assert v.feed(b"") == []
    v.eof()
    assert v.ledger == {}


@pytest.mark.parametrize("mode", ["tree", "push"])
def test_forged_digest_wellformed_is_rejected(mode):
    rng = random.Random(303)
    good = make_waybill(rng, 1)
    forged = make_waybill(rng, 2, forged=True)  # 结构良好但摘要伪造
    v = StreamValidator(mode=mode)
    v.feed(good)
    v.feed(forged)
    v.eof()
    assert set(v.ledger) == {"W000001"}
    assert v.counters.rejected == 1
