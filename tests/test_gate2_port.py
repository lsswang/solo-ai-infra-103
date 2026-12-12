"""验收第二关：口岸放行台四向验算、滞后快照回查、旧证防改、邻单放行。"""

import random
import sqlite3

import pytest

from coldchain import PortDesk, ReleaseDecision, StreamValidator
from tests.factories import make_waybill


def _cleared_record(index, rng, over_temp):
    blob = make_waybill(rng, index, over_temp=over_temp)
    v = StreamValidator(mode="tree")
    rec = v.feed(blob)[0]
    v.eof()
    return rec


@pytest.fixture
def desk():
    d = PortDesk(":memory:")
    d.add_cold_zone("bonded-A", capacity=10)
    yield d
    d.close()


def test_super_temp_flips_release_to_hold(desk):
    rng = random.Random(1)
    # 合规老版本：温度停在限值内
    ok = _cleared_record(1, rng, over_temp=False)
    ok["shipment_id"] = "S-HOT"
    desk.ingest_cleared_waybill(ok)
    assert desk.evaluate("S-HOT") == ReleaseDecision.RELEASED
    cert_old = desk.issue_certificate("S-HOT")
    assert cert_old["decision"] == ReleaseDecision.RELEASED

    # 上游新核平运单显示运输途中超温漂移 → 即刻翻盘扣留
    hot = _cleared_record(2, rng, over_temp=True)
    hot["shipment_id"] = "S-HOT"
    desk.ingest_cleared_waybill(hot)
    assert desk.evaluate("S-HOT") == ReleaseDecision.TEMP_HOLD
    cert_new = desk.issue_certificate("S-HOT")
    assert cert_new["decision"] == ReleaseDecision.TEMP_HOLD
    # 老证仍是发证时的合规快照，不受翻盘影响
    again = desk.get_certificate(cert_old["cert_id"])
    assert again["decision"] == ReleaseDecision.RELEASED
    assert again["digest"] == cert_old["digest"]
    assert again["max_temp"] == cert_old["max_temp"]


def test_lagging_snapshot_recheck_keeps_history(desk):
    rng = random.Random(2)
    recs = []
    for i in range(3):
        r = _cleared_record(10 + i, rng, over_temp=False)
        r["shipment_id"] = "S-LAG"
        desk.ingest_cleared_waybill(r)
        recs.append(desk.issue_certificate("S-LAG"))
    # 超温新版本到达
    hot = _cleared_record(99, rng, over_temp=True)
    hot["shipment_id"] = "S-LAG"
    desk.ingest_cleared_waybill(hot)
    assert desk.evaluate("S-LAG") == ReleaseDecision.TEMP_HOLD
    # 逐号回查历史证：快照与裁定全部保持发证原样
    history = desk.list_certificates("S-LAG")
    assert len(history) == 3
    for issued, snap in zip(history, recs):
        assert issued["digest"] == snap["digest"]
        assert issued["decision"] == ReleaseDecision.RELEASED
        assert issued["max_temp"] == snap["max_temp"]
    # 最新快照确实已翻盘
    assert desk.latest_snapshot("S-LAG")["digest"] == hot["digest"]


def test_local_inspection_flag_holds_without_super_temp(desk):
    rng = random.Random(3)
    rec = _cleared_record(20, rng, over_temp=False)
    rec["shipment_id"] = "S-FLAG"
    desk.ingest_cleared_waybill(rec)
    assert desk.evaluate("S-FLAG") == ReleaseDecision.RELEASED
    desk.flag_inspection("S-FLAG", reason="random-customs")
    assert desk.evaluate("S-FLAG") == ReleaseDecision.INSPECTION_HOLD
    desk.clear_inspection("S-FLAG")
    assert desk.evaluate("S-FLAG") == ReleaseDecision.RELEASED


def test_full_cold_storage_pends_while_neighbor_releases(desk):
    rng = random.Random(4)
    a = _cleared_record(30, rng, over_temp=False)
    a["shipment_id"] = "S-A"
    b = _cleared_record(31, rng, over_temp=False)
    b["shipment_id"] = "S-B"
    desk.ingest_cleared_waybill(a)
    desk.ingest_cleared_waybill(b)
    # 占满全部保税冷库位
    desk.occupy_slots("bonded-A", 10)
    assert desk.free_capacity() == 0
    assert desk.evaluate("S-A") == ReleaseDecision.STORAGE_PENDING
    # 隔壁货运同样无布控、无超温，但库位是全局资源——库位满时同样暂缓；
    # 释放库位后两单均顺利放行
    desk.free_slots("bonded-A", 10)
    assert desk.evaluate("S-A") == ReleaseDecision.RELEASED
    assert desk.evaluate("S-B") == ReleaseDecision.RELEASED


def test_neighbor_shipment_independent_release(desk):
    rng = random.Random(5)
    held = _cleared_record(40, rng, over_temp=True)
    held["shipment_id"] = "S-HELD"
    fine = _cleared_record(41, rng, over_temp=False)
    fine["shipment_id"] = "S-FINE"
    desk.ingest_cleared_waybill(held)
    desk.ingest_cleared_waybill(fine)
    desk.flag_inspection("S-HELD")
    assert desk.evaluate("S-HELD") == ReleaseDecision.TEMP_HOLD  # 超温优先
    # 邻单无布控、冷位富足 → 顺利放行
    assert desk.evaluate("S-FINE") == ReleaseDecision.RELEASED
    cert = desk.issue_certificate("S-FINE")
    assert cert["decision"] == ReleaseDecision.RELEASED


def test_certificates_are_immutable(desk):
    rng = random.Random(6)
    rec = _cleared_record(50, rng, over_temp=False)
    rec["shipment_id"] = "S-IMM"
    desk.ingest_cleared_waybill(rec)
    cert = desk.issue_certificate("S-IMM")
    err = desk.attempt_tamper_certificate(cert["cert_id"])
    assert "immutable" in err
    # 直接 DELETE 也必须被拒
    with pytest.raises(sqlite3.IntegrityError):
        desk._db.execute(
            "DELETE FROM release_certs WHERE cert_id=?", (cert["cert_id"],)
        )
    desk._db.rollback()
    untouched = desk.get_certificate(cert["cert_id"])
    assert untouched["digest"] == cert["digest"]
    assert untouched["decision"] == ReleaseDecision.RELEASED


def test_storage_capacity_check_constraint(desk):
    with pytest.raises(sqlite3.IntegrityError):
        desk.occupy_slots("bonded-A", 11)  # 超出容量被 CHECK 拒绝
    desk._db.rollback()
    assert desk.free_capacity() == 10
