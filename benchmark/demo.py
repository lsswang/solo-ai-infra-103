"""端到端演示：流式防早泄校验 + 口岸四向裁定。

运行: python3 benchmark/demo.py
"""

import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coldchain import (
    LegacyIngestor,
    PortDesk,
    ReleaseDecision,
    StreamValidator,
    tamper_waybill,
)
from coldchain.markup import random_chunks
from tests.factories import make_waybill


def main() -> None:
    rng = random.Random(2026)

    # 1) 造一条夹杂残单/伪单/重叠重传的冷链通道
    good = [make_waybill(rng, i, over_temp=(i == 2)) for i in range(6)]
    forged = tamper_waybill(make_waybill(rng, 77, forged=True), rng)
    half = make_waybill(rng, 88)[:80]  # 半途截断的残缺运单
    stream = b"".join(
        [good[0], forged, good[1], half, good[2], good[3], good[0]]  # 末位重传
    )
    chunks = random_chunks(stream, rng, max_size=31)

    print("== 旧法（见批号即入库）演示早泄 ==")
    legacy = LegacyIngestor()
    for c in chunks:
        legacy.feed(c)
    legacy.eof()
    print(f"  旧法提前外泄批号记录: {len(legacy.leaked)} 条（含残单/伪单）")

    for mode in ("tree", "push"):
        print(f"\n== 流式校验器 mode={mode} ==")
        v = StreamValidator(mode=mode)
        if mode == "push":
            v._push.fine_grained = True
        committed = []
        for c in chunks:
            committed.extend(v.feed(c))
        v.eof()
        ctr = v.counters
        print(f"  接受={ctr.accepted} 拒收={ctr.rejected} 残缺={ctr.truncated} "
              f"重传幂等={ctr.duplicate_retransmit} 重同步={ctr.resyncs}")
        print(f"  落账运单: {sorted(v.ledger)}")
        # 流内唯一合法单号为 W0..W3（good[0] 末尾重传，幂等收口一次）
        assert ctr.accepted == 4 and ctr.duplicate_retransmit == 1
        assert ctr.rejected == 1 and ctr.truncated == 1
        assert all(r["waybill_id"] not in ("W000077", "W000088") for r in committed)

        # 2) 核平运单接入口岸放行台
        desk = PortDesk(":memory:")
        desk.add_cold_zone("bonded-A", capacity=4)
        for rec in v.ledger.values():
            desk.ingest_cleared_waybill(rec)

        print("\n== 口岸四向裁定 ==")
        # 超温单（W000002 -> 同 shipment 的最新快照翻盘）
        hot_shipment = v.ledger["W000002"]["shipment_id"]
        ok_shipment = v.ledger["W000001"]["shipment_id"]
        print(f"  超温货运 {hot_shipment}: {desk.evaluate(hot_shipment).value}")
        cert = desk.issue_certificate(ok_shipment)
        print(f"  合规货运 {ok_shipment}: {desk.evaluate(ok_shipment).value} "
              f"-> 证号 {cert['cert_id']}")
        desk.flag_inspection(ok_shipment)
        print(f"  挂布控后        : {desk.evaluate(ok_shipment).value}")
        desk.clear_inspection(ok_shipment)
        desk.occupy_slots("bonded-A", 4)
        print(f"  冷库占满后      : {desk.evaluate(ok_shipment).value}")
        desk.free_slots("bonded-A", 4)
        print(f"  解除后邻单      : {desk.evaluate(ok_shipment).value}")
        err = desk.attempt_tamper_certificate(cert["cert_id"])
        print(f"  旧证改写尝试    : 被拒（{err}）")
        assert desk.evaluate(hot_shipment) == ReleaseDecision.TEMP_HOLD
        desk.close()

    print("\n端到端演示完成 ✓")


if __name__ == "__main__":
    main()
