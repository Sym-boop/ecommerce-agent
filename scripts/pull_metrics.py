"""投放效果回流：按平台报表拉取的口径导入数据（幂等 upsert）。

**这个脚本解决什么问题**

「效果回流」在答辩时最容易被追问「数据从哪来」。真实企业里的通路是
**Marketing API 按计划/创意维度拉报表**（千川开放平台支持 advertiser / ad /
creative 三级），拿到的是「某素材某天」的展示、点击、消耗、转化。

没有广告主授权时拉不到真接口，但**数据形状和落库语义可以先对齐**：

    report(ad_id, platform, date, impressions, clicks, spend, conversions)
        → metrics_ingest.record_batch(...)
        → 幂等键 (ad_id, platform, date)：同一天重推**覆盖而非累加**

所以这个脚本既能吃「后台导出的报表文件」（现在可用），
也能在拿到授权后换成 API 拉取——**只替换取数那一层，落库与聚合不动**。

**幂等自证**：脚本会打印导入前后该素材的累计值。同一份文件跑两次，
第二次之后累计值必须**完全不变**——这就是「平台重推不会让曝光翻倍」的证据。

用法：
    python scripts/pull_metrics.py --file data/samples/metrics_report.csv
    python scripts/pull_metrics.py --file report.csv --source report_file --dry-run
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
os.chdir(_ROOT)

# 报表列名 → 内部字段。真实导出表的表头中英文混杂，这里一次性兼容
_COLUMNS = {
    "ad_id": ("ad_id", "素材id", "素材ID", "广告id", "创意id"),
    "platform": ("platform", "平台"),
    "date": ("date", "日期", "统计日期"),
    "impressions": ("impressions", "展示", "展示数", "曝光", "曝光数"),
    "clicks": ("clicks", "点击", "点击数"),
    "spend": ("spend", "消耗", "花费", "消耗金额"),
    "conversions": ("conversions", "转化", "转化数", "成交数"),
}


def _pick(row: dict[str, str], key: str) -> str:
    for name in _COLUMNS[key]:
        for col, value in row.items():
            if (col or "").strip().lower() == name.lower():
                return str(value or "").strip()
    return ""


def load_report(path: Path) -> list[dict[str, Any]]:
    """读报表文件（CSV 或 JSON 数组），返回归一化后的行。"""
    if path.suffix.lower() == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw if isinstance(raw, list) else raw.get("rows") or []
        return [r for r in rows if isinstance(r, dict)]
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def normalize(rows: list[dict[str, Any]]) -> tuple[list[dict], list[str]]:
    """把报表行转成 metrics_ingest 需要的结构；缺 ad_id 的行丢弃并记录。"""
    out, bad = [], []
    for i, row in enumerate(rows, start=2):
        ad_id = _pick(row, "ad_id")
        if not ad_id:
            bad.append(f"第 {i} 行缺 ad_id")
            continue
        item = {
            "ad_id": ad_id,
            "platform": _pick(row, "platform"),
            "date": _pick(row, "date"),
            "impressions": _pick(row, "impressions") or 0,
            "clicks": _pick(row, "clicks") or 0,
            "spend": _pick(row, "spend") or 0,
            "conversions": _pick(row, "conversions") or 0,
        }
        out.append(item)
    return out, bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True, help="报表文件（.csv / .json）")
    ap.add_argument("--source", default="report_file",
                    help="来源编码：report_file（平台导出）或 marketing_api_report（API 拉取）")
    ap.add_argument("--dry-run", action="store_true", help="只校验不落库")
    args = ap.parse_args()

    path = Path(args.file)
    if not path.exists():
        print(f"❌ 文件不存在：{path}")
        return 1

    from app.common import metrics_ingest, provenance

    raw = load_report(path)
    items, bad = normalize(raw)
    print(f"报表：{path.name}  行数 {len(raw)}  可导入 {len(items)}  丢弃 {len(bad)}")
    for b in bad[:5]:
        print("   ⚠️", b)

    if not items:
        print("没有可导入的行")
        return 1

    # 取第一条涉及的素材，打印导入前后的累计值（用于自证幂等）
    probe_ad = items[0]["ad_id"]
    before = metrics_ingest._totals(probe_ad)
    print(f"\n导入前 {probe_ad} 累计：展示 {before.get('impressions')} / 点击 {before.get('clicks')} "
          f"/ 消耗 {before.get('spend')} / 转化 {before.get('conversions')}")

    if args.dry_run:
        print("\n--dry-run：不落库。校验样例：")
        print(" ", json.dumps(items[0], ensure_ascii=False))
        return 0

    result = metrics_ingest.record_batch(items)
    after = metrics_ingest._totals(probe_ad)
    print(f"入库结果：{json.dumps({k: v for k, v in result.items() if k != 'rows'}, ensure_ascii=False)[:200]}")
    print(f"导入后 {probe_ad} 累计：展示 {after.get('impressions')} / 点击 {after.get('clicks')} "
          f"/ 消耗 {after.get('spend')} / 转化 {after.get('conversions')}")

    # 幂等自证：累计值应当等于「该素材每天的报表值之和」，而不是「行数 × 报表值」
    print("\n幂等说明：主键 (ad_id, platform, date)，同一天重推会覆盖。"
          "把这份文件再跑一次，上面的累计值应保持不变。")

    provenance.record(
        provenance.KIND_METRICS, args.source, count=len(items),
        note=f"报表回流：{path.name}，{len(items)} 行，幂等键 (ad_id, platform, date)",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
