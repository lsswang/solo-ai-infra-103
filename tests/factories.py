"""测试共享：确定性造单工厂（中文药名 + 字符实体 + 温度节点）。"""

import random

from coldchain.markup import build_waybill

DRUGS = [
    "重组人&干扰素 α-2b 注射液 №1",
    "灭活疫苗（Vero 细胞）®",
    "人免疫球蛋白 pH 4.0 注射液 50mg/ml",
    "单克隆抗体 <抗PD-1> 冻干粉针 100mg",
    "细胞治疗产品 CAR-T 悬液（2~8℃）",
    "胰岛素笔芯 300IU/3ml 门冬胰岛素",
    "阿达木单抗注射液 40mg/0.4ml",
    "新冠mRNA疫苗 核苷修饰 0.5ml ×10",
]


def make_batches(rng: random.Random, n: int):
    batches = []
    for i in range(n):
        batches.append(
            {
                "lot": f"L-{rng.randrange(10 ** 6):06d}-{i}",
                "temp": round(rng.uniform(2.0, 9.9), 2),
                "drug": rng.choice(DRUGS),
            }
        )
    return batches


def make_waybill(rng: random.Random, index: int, *, forged: bool = False,
                 over_temp: bool = False):
    n = rng.randrange(1, 5)
    batches = make_batches(rng, n)
    limit = 8.0
    max_temp = round(rng.uniform(8.5, 11.0), 2) if over_temp else round(
        rng.uniform(2.0, 7.9), 2
    )
    return build_waybill(
        f"W{index:06d}",
        f"S{index % 50:04d}",
        batches,
        temp_limit=limit,
        max_temp=max_temp,
        forged_digest=forged,
    )
