"""生成样例商品目录（补充到 200 条），用于「商品库」滚动列表演示。

**诚实边界**

原来的 `data/raw/our_products.csv` 是项目自带的少量示例（模拟商家在售）。
为了让“商品库”看起来像真实场景（几百个 SKU、可搜索、可翻页），这个脚本生成
**额外的样例商品**写到**单独的文件** `our_products_extra.csv`：

- 原文件 `our_products.csv` 不动（保持它原本的样子）
- 生成的行带 `source=sample_catalog` 标记
- 生成数据**只用于界面与分页/搜索的演示**，不代表真实商家库存

分开两个文件的理由：如果直接往里加 200 行，就再也分不清哪些是原始样例、
哪些是生成的。来源标记必须能追溯到文件级。

用法：
    python scripts/gen_sample_products.py            # 追加到 200 条
    python scripts/gen_sample_products.py --target 500
"""
from __future__ import annotations

import argparse
import csv
import random
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
RAW = _ROOT / "data" / "raw"
ORIGINAL = RAW / "our_products.csv"
EXTRA = RAW / "our_products_extra.csv"

# 与真实语料一致的类目分布（复用 copy_processed.json 的 28 个类目）
CATEGORIES = [
    "水杯", "蓝牙耳机", "保温杯", "手机壳", "充电宝", "电动牙刷", "面霜", "洗面奶",
    "香水", "口红", "连衣裙", "T恤", "牛仔裤", "运动鞋", "拖鞋", "背包", "行李箱",
    "被子", "枕头", "四件套", "锅具", "刀具", "餐具", "收纳盒", "拖把", "纸巾",
    "猫粮", "狗粮",
]
PREFIX = ["轻便", "大容量", "静音", "便携", "加厚", "速干", "透气", "折叠", "复古", "极简"]
SUFFIX = ["基础款", "升级款", "Pro", "mini", "套装", "礼盒装", "家用", "户外", "学生款", "通勤款"]


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.DictReader(f) if (r.get("name") or "").strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=200, help="商品总数目标（含原始）")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    original = read_rows(ORIGINAL)
    print(f"原始目录：{ORIGINAL.name} → {len(original)} 条")

    need = max(0, args.target - len(original))
    if need == 0:
        print(f"已达目标 {args.target} 条，无需生成")
        return 0

    rng = random.Random(args.seed)
    rows = []
    used_names: set[str] = set()
    i = 0
    while len(rows) < need:
        i += 1
        cat = rng.choice(CATEGORIES)
        name = f"{rng.choice(PREFIX)}{cat}{rng.choice(SUFFIX)}"
        if name in used_names:
            name = f"{name}{i}"
        used_names.add(name)
        rows.append({
            "sku": f"SKU-{i:05d}",
            "name": name,
            "category": cat,
            "price": f"{rng.choice([19.9, 29.9, 39.9, 59.9, 79.9, 99.0, 129.0, 199.0, 299.0])}",
            # 卖点从类目 + 随机属性拼，保证前端有内容可展示
            "sell_points": f"{rng.choice(PREFIX)},{rng.choice(['耐用', '高颜值', '好评多'])}",
            "source": "sample_catalog",     # ← 来源标记：生成样例
        })

    with EXTRA.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["sku", "name", "category", "price", "sell_points", "source"])
        writer.writeheader()
        writer.writerows(rows)

    print(f"✅ 已生成 {len(rows)} 条样例 → {EXTRA.name}")
    print(f"   合计：{len(original)}（原始）+ {len(rows)}（样例）= {len(original) + len(rows)} 条")
    print("   注意：生成数据的 source=sample_catalog，仅用于分页/搜索演示。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
