"""给 RAG 语料打来源标记并去重。

**为什么单独一个脚本**

「语料从哪来、入库前做了什么」是面试必问点。光在文档里写「做过来源标记与去重」
没有说服力 —— 得有一个**可重复执行、结果可核对**的步骤。

这个脚本做三件事：

1. **去重**：按正文归一化后做精确去重（去掉空白与标点差异），
   保留首次出现的那条。重复语料会让 RAG 召回被同一段文本占满 Top-K。
2. **打来源**：给每条补 `source` 字段。当前语料是**项目内置的合成样例**
   （按三平台风格构造，用于离线评测与演示），所以标记为 `synthetic_sample`，
   **不冒充真实商家数据**。生产接入时这一步换成 `merchant_export` /
   `public_catalog`，下游逻辑不用改。
3. **登记**：把「本次处理了多少条、去重多少、来源是什么、批次号」写进溯源日志。

用法：
    python scripts/tag_corpus_source.py            # 就地更新
    python scripts/tag_corpus_source.py --dry-run  # 只看会改什么
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
os.chdir(_ROOT)

CORPUS = _ROOT / "data" / "processed" / "copy_processed.json"


def _norm(text: str) -> str:
    """归一化：去掉所有空白与常见标点，用于判定「实际是同一段话」。"""
    return re.sub(r"[\s，。！？、；：,.!?;:\"'“”‘’()（）【】\[\]-]+", "", text or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="synthetic_sample",
                    help="来源编码：synthetic_sample / merchant_export / public_catalog")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not CORPUS.exists():
        print(f"❌ 语料文件不存在：{CORPUS}")
        return 1

    from app.common import provenance

    data = json.loads(CORPUS.read_text(encoding="utf-8"))
    items = data if isinstance(data, list) else data.get("items") or []
    print(f"语料：{CORPUS.name}  原始 {len(items)} 条")

    seen: dict[str, int] = {}
    kept: list[dict] = []
    dropped = 0
    retagged = 0

    for doc in items:
        key = _norm(doc.get("text") or doc.get("content") or doc.get("original_title") or "")
        if key and key in seen:
            dropped += 1
            continue
        if key:
            seen[key] = len(kept)
        if doc.get("source") != args.source:
            retagged += 1
        doc["source"] = args.source
        kept.append(doc)

    # 统计
    platforms: dict[str, int] = {}
    for d in kept:
        p = str(d.get("platform") or "unknown")
        platforms[p] = platforms.get(p, 0) + 1
    print(f"  去重删除 {dropped} 条  →  保留 {len(kept)} 条")
    print(f"  来源标记为 {args.source}：改写 {retagged} 条")
    print(f"  平台分布：{platforms}")

    if args.dry_run:
        print("\n--dry-run：不写盘")
        return 0

    payload = kept if isinstance(data, list) else {**data, "items": kept}
    tmp = CORPUS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CORPUS)
    print(f"✅ 已写回 {CORPUS.relative_to(_ROOT)}")

    provenance.record(
        provenance.KIND_CORPUS, args.source, count=len(kept),
        note=f"语料标记与去重：原始 {len(items)}，去重删除 {dropped}，保留 {len(kept)}",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
