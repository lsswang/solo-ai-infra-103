"""验收第一关：流式切割鲁棒性、残伪单零泄漏重同步、重叠重传、旧法早泄对照。"""

import random

import pytest

from coldchain import (
    LegacyIngestor,
    StreamValidator,
    tamper_waybill,
    truncate_stream,
)
from coldchain.markup import random_chunks, slow_chunks
from tests.factories import make_waybill

MODES = ["tree", "push"]


def _build_stream(n_valid, rng, *, inject_bad=False):
    parts = []
    valid_ids = []
    for i in range(n_valid):
        wb = make_waybill(rng, i)
        parts.append(wb)
        valid_ids.append(f"W{i:06d}")
        if inject_bad and i % 7 == 3:
            # 插入篡改伪单（摘要/计数/垃圾三种模式随机）
            bad = make_waybill(rng, 100_000 + i)
            parts.append(tamper_waybill(bad, rng))
        if inject_bad and i % 11 == 5:
            # 插入半途截断的残缺运单，其后紧跟一张合法单
            half = make_waybill(rng, 200_000 + i)
            parts.append(truncate_stream(half, rng))
            parts.append(b"junk-bytes-between-orders")
    return b"".join(parts), valid_ids


@pytest.mark.parametrize("mode", MODES)
def test_zero_length_packets_are_noop(mode):
    rng = random.Random(42)
    blob, ids = _build_stream(20, rng)
    v = StreamValidator(mode=mode)
    out = []
    # 大量零长哑包夹杂真实切片
    for c in random_chunks(blob, rng, max_size=64):
        out.extend(v.feed(b""))
        out.extend(v.feed(c))
        out.extend(v.feed(b""))
    v.eof()
    assert out == [] or all(isinstance(r, dict) for r in out)
    assert set(v.ledger) == set(ids)
    assert v.counters.accepted == len(ids)


@pytest.mark.parametrize("mode", MODES)
def test_single_byte_slow_drip(mode):
    rng = random.Random(7)
    blob, ids = _build_stream(8, rng)
    v = StreamValidator(mode=mode)
    for c in slow_chunks(blob):
        v.feed(c)
    v.eof()
    assert set(v.ledger) == set(ids)
    ref = StreamValidator.reference_parse(blob)
    assert v.ledger == ref


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("split", [1, 2, 3, 5, 7, 13, 31, 64, 127, 257, 333])
def test_three_hundred_plus_split_points(mode, split):
    rng = random.Random(split * 101 + 3)
    blob, ids = _build_stream(15, rng)
    v = StreamValidator(mode=mode)
    pos = 0
    while pos < len(blob):
        v.feed(blob[pos : pos + split])
        pos += split
    v.eof()
    assert set(v.ledger) == set(ids)
    ref = StreamValidator.reference_parse(blob)
    assert v.ledger == ref
    # 摘要逐单与黄金参照一致
    for wid in ids:
        assert v.ledger[wid]["digest"] == ref[wid]["digest"]
        assert v.ledger[wid]["batches"] == ref[wid]["batches"]


@pytest.mark.parametrize("mode", MODES)
def test_splits_cut_quotes_entities_and_multibyte(mode):
    rng = random.Random(99)
    blob, ids = _build_stream(30, rng)
    # 随机切点天然会劈开属性引号、&#xxxx; 实体与 UTF-8 中文三字节序列
    chunks = random_chunks(blob, rng, max_size=3)
    v = StreamValidator(mode=mode)
    for c in chunks:
        v.feed(c)
    v.eof()
    assert v.ledger == StreamValidator.reference_parse(blob)


@pytest.mark.parametrize("mode", MODES)
def test_truncated_and_tampered_zero_leakage_resync(mode):
    rng = random.Random(2024)
    blob, ids = _build_stream(40, rng, inject_bad=True)
    chunks = random_chunks(blob, rng, max_size=37)
    v = StreamValidator(mode=mode)
    committed = []
    for c in chunks:
        committed.extend(v.feed(c))
    v.eof()
    # 合法单全部落账，伪单/残单 ID 绝不出现在账本
    assert set(v.ledger) == set(ids)
    assert all(not r["waybill_id"].startswith(("W1", "W2")) or
               r["waybill_id"] in ids for r in committed)
    # 提交记录里没有任何来自坏单的批号
    for rec in committed:
        assert rec["waybill_id"] in ids
    assert v.counters.rejected > 0 or v.counters.truncated > 0
    # 与整文件黄金参照逐单对齐
    assert v.ledger == StreamValidator.reference_parse(blob)


@pytest.mark.parametrize("mode", MODES)
def test_truncation_mid_waybill_rolls_back_cleanly(mode):
    rng = random.Random(5)
    good1 = make_waybill(rng, 1)
    good2 = make_waybill(rng, 2)
    victim = make_waybill(rng, 3)
    cut = len(victim) // 2  # 恰好在批号中间截断，无闭合标签
    blob = good1 + victim[:cut]
    v = StreamValidator(mode=mode)
    for c in random_chunks(blob, rng, max_size=11):
        v.feed(c)
    v.eof()
    assert set(v.ledger) == {"W000001"}
    assert v.counters.truncated == 1
    # 重连后同通道继续来单：立即重同步，后续合法单照常落账
    for c in random_chunks(good2, rng, max_size=11):
        v.feed(c)
    v.eof()
    assert set(v.ledger) == {"W000001", "W000002"}


@pytest.mark.parametrize("mode", MODES)
def test_overlapping_retransmit_idempotent(mode):
    rng = random.Random(11)
    wb1 = make_waybill(rng, 1)
    wb2 = make_waybill(rng, 2)
    v = StreamValidator(mode=mode)
    v.feed(wb1)
    v.feed(wb2)
    # 重叠区段重传：wb1 的后 60% + wb2 全量 + 再来一次完整 wb1
    overlap = wb1[int(len(wb1) * 0.4) :] + wb2 + wb1
    for c in random_chunks(overlap, rng, max_size=23):
        v.feed(c)
    v.eof()
    assert set(v.ledger) == {"W000001", "W000002"}
    assert v.counters.accepted == 2
    assert v.counters.duplicate_retransmit >= 2


@pytest.mark.parametrize("mode", MODES)
def test_same_id_conflicting_content_rejected(mode):
    rng = random.Random(13)
    wb = make_waybill(rng, 1)
    evil = make_waybill(rng, 1)  # 同号但内容不同（摘要不同）
    v = StreamValidator(mode=mode)
    v.feed(wb)
    v.feed(evil)
    v.eof()
    assert v.counters.conflict_rejected == 1
    assert v.ledger["W000001"]["digest"] == StreamValidator.reference_parse(
        wb
    )["W000001"]["digest"]


def test_legacy_ingestor_leaks_half_orders():
    """旧法复原：残单/伪单的批号在闭合前即外泄。"""
    rng = random.Random(17)
    victim = make_waybill(rng, 9)
    blob = victim[: len(victim) // 2]  # 半途截断
    legacy = LegacyIngestor()
    leaked = []
    for c in slow_chunks(blob):
        leaked.extend(legacy.feed(c))
    legacy.eof()
    assert len(legacy.leaked) > 0  # 缺陷坐实：未核平批号已外泄
    # 新校验器同样输入零早泄
    v = StreamValidator(mode="tree")
    for c in slow_chunks(blob):
        assert v.feed(c) == []
    v.eof()
    assert v.ledger == {}
    assert v.counters.truncated == 1


def test_both_implementations_agree_on_messy_stream():
    rng = random.Random(777)
    blob, ids = _build_stream(50, rng, inject_bad=True)
    chunks = random_chunks(blob, rng, max_size=29)
    results = {}
    for mode in MODES:
        v = StreamValidator(mode=mode)
        if mode == "push":
            v._push.fine_grained = True  # 强制细粒度增量推送路径
        for c in chunks:
            v.feed(c)
        v.eof()
        results[mode] = v
    assert results["tree"].ledger == results["push"].ledger
    assert results["tree"].ledger == StreamValidator.reference_parse(blob)
