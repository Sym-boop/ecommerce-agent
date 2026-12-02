"""生成规模测试用的合成数据（**不写入真实数据目录**）。

**为什么需要**

项目当前真实数据量很小（语料 87 条、物料 7 条），面试一问「上万条时还成立吗」
就答不上。补规模有两条路：

1. 等真实业务数据 —— 拿不到
2. **造合成数据做压力测试** —— 能立刻回答「1 万条 / 10 万行时延迟是多少」

合成数据只能证明**工程可扩展性**，不能证明**业务效果**（相关性是编的）。
所以脚本把所有产物的 `source` 标成 `synthetic_scale`，和真实数据严格区分开，
默认写到 `data/synthetic/`，**绝不污染** `data/processed/` 与 `data/ads.json`。

用法：
    python scripts/gen_synthetic_data.py                    # 默认 2000 商品 / 10000 语料 / 100000 报表
    python scripts/gen_synthetic_data.py --corpus 50000      # 自定义规模
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_OUT = _ROOT / "data" / "synthetic"

# 复用真实语料里的类目，保证合成的类目分布与真实场景同构（不是纯随机字符串）
_CATEGORIES = [
    "水杯", "蓝牙耳机", "保温杯", "手机壳", "充电宝", "电动牙刷", "面霜", "洗面奶",
    "香水", "口红", "连衣裙", "T恤", "牛仔裤", "运动鞋", "拖鞋", "背包", "行李箱",
    "被子", "枕头", "四件套", "锅具", "刀具", "餐具", "收纳盒", "拖把", "纸巾",
    "猫粮", "狗粮",
]
_PLATFORMS = ["xiaohongshu", "tiktok", "amazon"]
_ADJECTIVES = ["轻便", "耐用", "高颜值", "大容量", "静音", "速干", "透气", "便携"]
_SCENES = ["通勤", "办公室", "出差", "健身", "露营", "居家", "学生党", "送礼"]


def gen_corpus(n: int, seed: int = 42) -> list[dict]:
    """生成语料：标题 + 正文 + 类目 + 平台，风格贴近真实爆款文案。"""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        cat = rng.choice(_CATEGORIES)
        adj = rng.choice(_ADJECTIVES)
        scene = rng.choice(_SCENES)
        plat = rng.choice(_PLATFORMS)
        title = f"{scene}{adj}{cat}，用了{ rng.randint(2, 30) }天说点实话"
        body = (
            f"我{scene}一直在找合适的{cat}，前后试过{rng.randint(2, 6)}个。"
            f"这个{adj}是真的，{rng.choice(['手感', '做工', '细节', '用料'])}比我预期的好。"
            f"用了{rng.randint(3, 60)}天，{rng.choice(['没出问题', '还是好用的', '没让我失望'])}。"
            f"适合{scene}的人，不适合追求极致的。"
        )
        out.append({
            "id": f"SYN-{i:06d}",
            "title": title,
            "text": body,
            "category": cat,
            "platform": plat,
            "source": "synthetic_scale",   # 与真实数据严格区分
        })
    return out


def gen_products(n: int, seed: int = 43) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        cat = rng.choice(_CATEGORIES)
        out.append({
            "id": f"SP-{i:06d}",
            "name": f"{rng.choice(_SCENES)}{cat}{i}",
            "category": cat,
            "price": round(rng.uniform(9.9, 599), 2),
            "sell_points": [f"{rng.choice(_ADJECTIVES)}", f"{rng.randint(10, 500)}ml"],
            "source": "synthetic_scale",
        })
    return out


def gen_metrics(n: int, ads: list[dict], seed: int = 44) -> list[dict]:
    """生成报表行：ad_id 取自传入的素材，日期回退 30 天，保证 clicks <= impressions。"""
    rng = random.Random(seed)
    today = date.today()
    out = []
    for i in range(n):
        ad = ads[rng.randrange(len(ads))]
        d = today - timedelta(days=rng.randint(0, 29))
        impressions = rng.randint(200, 50000)
        clicks = rng.randint(0, max(1, impressions // 3))
        conversions = rng.randint(0, max(1, clicks // 4))
        out.append({
            "ad_id": ad["id"],
            "platform": ad["platform"],
            "date": d.isoformat(),
            "impressions": impressions,
            "clicks": clicks,
            "spend": round(clicks * rng.uniform(0.3, 3.5), 2),
            "conversions": conversions,
        })
    return out


def gen_ads(n: int, seed: int = 45) -> list[dict]:
    rng = random.Random(seed)
    return [
        {
            "id": f"SAD-{i:06d}",
            "title": f"{rng.choice(_SCENES)}{rng.choice(_CATEGORIES)}素材{i}",
            "type": "copy",
            "platform": rng.choice(_PLATFORMS),
            "category": rng.choice(_CATEGORIES),
            "stage": "delivered",
            "source": "synthetic_scale",
        }
        for i in range(n)
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", type=int, default=10000)
    ap.add_argument("--products", type=int, default=2000)
    ap.add_argument("--ads", type=int, default=2000)
    ap.add_argument("--metrics", type=int, default=100000)
    ap.add_argument("--out", default=str(_OUT))
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    print("Generating synthetic data (NOT real data, source=synthetic_scale)")
    corpus = gen_corpus(args.corpus)
    products = gen_products(args.products)
    ads = gen_ads(args.ads)
    metrics = gen_metrics(args.metrics, ads)

    files = {
        "corpus.json": corpus,
        "products.json": products,
        "ads.json": ads,
        "metrics.json": metrics,
    }
    for name, payload in files.items():
        p = out / name
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        print(f"  {name:<14} {len(payload):>7} rows  {p.stat().st_size/1024/1024:>6.1f} MB")

    print(f"\n输出目录：{out}")
    print("注意：这些是**合成数据**，只用于规模/延迟测试，不代表业务效果。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
