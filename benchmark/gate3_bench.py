"""验收第三关：12000 份有效冷链运单 + 2000 份残伪单的单核性能基准。

红线：
- 单核处理总耗时 < 800ms（计时轮关闭 tracemalloc，多轮取中位数）
- 驻留内存高点 < 128 MiB（独立内存轮测量，避免探针开销污染计时）
- 分项汇报“框定切片”与“解析核账”耗时
- 两路实现（tree / push）落账集合必须逐单一致，且与整文件黄金参照对齐
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import sys
import time
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coldchain import StreamValidator, tamper_waybill, truncate_stream
from coldchain.markup import random_chunks
from tests.factories import make_waybill

VALID_N = 12_000
BAD_N = 2_000
BUDGET_MS = 800.0
MEM_LIMIT_MIB = 128.0
TIMED_ROUNDS = 5


def build_dataset(seed: int = 2026):
    rng = random.Random(seed)
    parts = []
    valid_ids = []
    bad_count = 0
    for i in range(VALID_N):
        parts.append(make_waybill(rng, i))
        valid_ids.append(f"W{i:06d}")
        if i % 6 == 0 and bad_count < BAD_N:
            if bad_count % 2 == 0:
                parts.append(tamper_waybill(make_waybill(rng, 900_000 + i), rng))
            else:
                parts.append(truncate_stream(make_waybill(rng, 800_000 + i), rng))
            bad_count += 1
    return b"".join(parts), valid_ids, bad_count


def _make_chunks(blob: bytes, chunk_size: int, seed: int = 31337):
    # 固定种子：两路实现面对完全相同的切点序列
    return random_chunks(blob, random.Random(seed), max_size=chunk_size)


def run_once(blob: bytes, mode: str, chunks) -> "StreamValidator":
    v = StreamValidator(mode=mode)
    for c in chunks:
        v.feed(c)
    v.eof()
    return v


def measure_time(blob, mode, chunk_size):
    rounds = []
    breakdowns = []
    last_counters = None
    for _ in range(TIMED_ROUNDS):
        chunks = _make_chunks(blob, chunk_size)
        t0 = time.perf_counter_ns()
        v = run_once(blob, mode, chunks)
        wall_ms = (time.perf_counter_ns() - t0) / 1e6
        rounds.append(wall_ms)
        c = v.counters
        # 分项取该轮内部计时（与墙钟同轮，口径一致）
        breakdowns.append((c.framing_ns / 1e6, c.audit_ns / 1e6, c.wall_ns / 1e6))
        last_counters = c
    med_idx = sorted(range(TIMED_ROUNDS), key=lambda k: rounds[k])[
        TIMED_ROUNDS // 2
    ]
    frame_ms, audit_ms, inner_wall_ms = breakdowns[med_idx]
    return (
        statistics.median(rounds),
        rounds,
        last_counters,
        frame_ms,
        audit_ms,
    )


def measure_memory(blob, mode, chunk_size):
    tracemalloc.start()
    v = run_once(blob, mode, _make_chunks(blob, chunk_size))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak / 1024 / 1024, v


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chunk-size", type=int, default=4096)
    args = parser.parse_args()

    print(f"造数: {VALID_N} 有效单 + {BAD_N} 残伪单 ...")
    blob, valid_ids, bad_count = build_dataset()
    print(f"流总长 {len(blob)/1e6:.2f} MB，实际坏单 {bad_count} 张")

    t_ref0 = time.perf_counter_ns()
    reference = StreamValidator.reference_parse(blob)
    ref_ms = (time.perf_counter_ns() - t_ref0) / 1e6
    assert set(reference) == set(valid_ids)

    failures = []
    for mode in ("tree", "push"):
        median_ms, rounds, c, frame_ms, audit_ms = measure_time(
            blob, mode, args.chunk_size
        )
        peak_mib, v = measure_memory(blob, mode, args.chunk_size)
        assert v.ledger == reference, f"{mode} 落账与黄金参照不一致"
        print("=" * 72)
        print(f"实现路线: {mode:4s}  切片上限 {args.chunk_size}B  "
              f"({TIMED_ROUNDS} 轮中位数)")
        print(f"  墙钟总耗时(中位) : {median_ms:9.2f} ms   (红线 {BUDGET_MS} ms)")
        print(f"  各轮明细(ms)     : {', '.join(f'{r:.1f}' for r in rounds)}")
        print(f"  ├ 框定切片耗时   : {frame_ms:9.2f} ms (中位轮)")
        print(f"  └ 解析核账耗时   : {audit_ms:9.2f} ms (中位轮)")
        print(f"  内存高点         : {peak_mib:9.2f} MiB (红线 {MEM_LIMIT_MIB} MiB)")
        print(f"  接受/拒收/残缺   : {c.accepted}/{c.rejected}/{c.truncated}")
        print(f"  重同步次数       : {c.resyncs}")
        print(f"  落账对齐黄金参照 : True")
        if median_ms >= BUDGET_MS:
            failures.append(f"{mode}: 超时 {median_ms:.1f}ms")
        if peak_mib >= MEM_LIMIT_MIB:
            failures.append(f"{mode}: 内存 {peak_mib:.1f}MiB 超限")
    print("=" * 72)
    print(f"整文件黄金参照解析: {ref_ms:.2f} ms, {len(reference)} 单")
    if failures:
        print("未达标:")
        for f in failures:
            print("  -", f)
        return 1
    print("全部达标 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
