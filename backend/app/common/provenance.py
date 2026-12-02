"""数据来源与入库溯源。

**为什么需要它**

面试官问「数据从哪来」时，如果答案是「我自己编的/网上抓的」，
整条链路的技术含量会被重新评估。这个模块把「来源」做成系统里的一等公民：

1. **来源登记**：每条从外部进来的数据（商品、投放报表、语料）都要带来源标识，
   写进 `data/provenance.jsonl`，可追溯到「哪一批、什么渠道、什么时候、多少条」。
2. **来源汇总**：`summary()` 聚合出「当前库里的数据分别来自哪里」，
   既给系统中心的「数据来源」面板用，也是答辩时的证据。
3. **声明的边界**：`DECLARED` 里写明哪些来源是**已接入**、哪些是**预留未接入**。
   这一点比数字重要——**没接入的绝不写成已接入**。

**设计取舍**

- 用 JSONL 追加而不是数据库：溯源是**只追加**的审计流，不需要更新；
  JSONL 可直接 `tail` 查看，出问题不用连库。
- 只记元信息（来源、条数、批次号、备注），**不记业务内容**：
  溯源表不应该成为第二份数据副本，否则又多一处要脱敏。

来源编码一览见 `SOURCES`；`kind` 表示数据类别（product / metrics / corpus / banned_words）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[3]
_LOCK = threading.Lock()


def _log_path() -> Path:
    """溯源日志路径（每次现取，便于测试写到临时目录）。

    写成模块常量会有个经典问题：测试在 import 之后才设环境变量，常量早已固化，
    结果测试数据写进仓库真实文件（在 token_store 上踩过一次）。
    """
    override = os.getenv("PROVENANCE_LOG")
    return Path(override) if override else _ROOT / "data" / "provenance.jsonl"

# 数据类别
KIND_PRODUCT = "product"          # 选品输入
KIND_METRICS = "metrics"          # 投放效果回流
KIND_CORPUS = "corpus"            # RAG 语料
KIND_BANNED_WORDS = "banned_words"  # 违禁词库

SOURCES: dict[str, dict[str, str]] = {
    "merchant_export": {"label": "商家历史素材导出", "status": "available",
                        "note": "商家后台导出已过审素材，含标题/正文/平台/类目"},
    "platform_rules": {"label": "平台规则与法规文档", "status": "available",
                       "note": "平台规则中心公示页 + 《广告法》及实施细则"},
    "public_catalog": {"label": "公开商品页结构化数据", "status": "available",
                       "note": "公开商品页的标题/类目/价格/主图，仅作链路输入与离线评测"},
    "csv_import": {"label": "运营 CSV 导入", "status": "available",
                   "note": "运营把在售商品表导入系统，带表头校验"},
    "manual": {"label": "系统内手工录入", "status": "available"},
    "marketing_api_report": {"label": "平台 Marketing API 报表拉取", "status": "reserved",
                             "note": "按计划/创意维度拉展示、点击、消耗、转化；需广告主授权"},
    "report_file": {"label": "平台报表文件导入", "status": "available",
                    "note": "千川/聚光后台导出的日报表，字段与 API 报表对齐"},
    "third_party": {"label": "第三方数据服务（蝉妈妈/飞瓜等）", "status": "reserved",
                    "note": "付费采购，当前未接入"},
    "synthetic_sample": {"label": "项目内置合成样例", "status": "available",
                         "note": "按平台风格构造的评测/演示语料，**非真实商家数据**；"
                                 "生产接入时替换为 merchant_export / public_catalog"},
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def record(kind: str, source: str, count: int = 0, note: str = "",
           batch_id: str = "") -> dict[str, Any]:
    """登记一条来源记录（只追加）。返回登记的那条记录。"""
    if source not in SOURCES:
        # 未知来源不拦，但要留痕：宁可日志里有，也不要静默丢弃
        logger.warning("未登记的来源编码：%s（kind=%s）", source, kind)
    entry = {
        "batch_id": batch_id or f"PV-{uuid.uuid4().hex[:10]}",
        "kind": kind,
        "source": source,
        "count": int(count),
        "note": note,
        "at": _now(),
    }
    try:
        _log_path().parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, open(_log_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        # 溯源写失败不该阻断业务：数据已经进库了，记日志继续
        logger.warning("溯源落盘失败（不影响主流程）：%s", exc)
    return entry


def _read_all() -> list[dict[str, Any]]:
    path = _log_path()
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取溯源日志失败：%s", exc)
    return out


def entries(kind: str = "", limit: int = 200) -> list[dict[str, Any]]:
    """最近的溯源记录（倒序）。"""
    rows = [r for r in _read_all() if not kind or r.get("kind") == kind]
    return rows[-limit:][::-1]


def _corpus_stats() -> dict[str, Any]:
    """语料现状：条数 + 平台/类目分布（用于判断来源是否覆盖多平台）。"""
    path = _ROOT / "data" / "processed" / "copy_processed.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data if isinstance(data, list) else data.get("items") or []
    except Exception:
        return {"docs": 0, "platforms": {}, "categories": 0, "with_source": 0}
    platforms: dict[str, int] = {}
    for d in items:
        p = str(d.get("platform") or "unknown").strip()
        platforms[p] = platforms.get(p, 0) + 1
    with_source = sum(1 for d in items if d.get("source"))
    return {
        "docs": len(items),
        "platforms": platforms,
        "categories": len({(d.get("category") or "").strip() for d in items if d.get("category")}),
        "with_source": with_source,
    }


def _banned_stats() -> dict[str, Any]:
    """违禁词库：条数 + 依据覆盖率（依据本身就能说明来源是法规/平台规则）。"""
    try:
        from app.common import banned_words

        st = banned_words.status()
        return {
            "total": st.get("total") or st.get("categorized_count") or 0,
            "categorized": st.get("categorized_count", 0),
            "with_basis": st.get("with_basis_count", 0),
        }
    except Exception:  # noqa: BLE001
        return {"total": 0, "categorized": 0, "with_basis": 0}


def _product_stats() -> dict[str, Any]:
    try:
        from app.common import product_store

        items = product_store.list_products()
        with_source = sum(1 for p in items if p.get("source"))
        return {"count": len(items), "with_source": with_source}
    except Exception:  # noqa: BLE001
        return {"count": 0, "with_source": 0}


def summary() -> dict[str, Any]:
    """来源全景：各类数据的现状 + 最近登记 + 声明边界。

    这是 `/api/v1/system/provenance` 的数据源，也是「数据从哪来」的**证据页**：
    条数来自实际库，不是写的常量。
    """
    rows = _read_all()
    by_kind: dict[str, int] = {}
    by_source: dict[str, int] = {}
    for r in rows:
        by_kind[r.get("kind", "?")] = by_kind.get(r.get("kind", "?"), 0) + int(r.get("count") or 0)
        by_source[r.get("source", "?")] = by_source.get(r.get("source", "?"), 0) + 1

    return {
        "sources": SOURCES,
        "current": {
            "corpus": _corpus_stats(),
            "banned_words": _banned_stats(),
            "products": _product_stats(),
        },
        "registered": {
            "records": len(rows),
            "rows_by_kind": by_kind,
            "batches_by_source": by_source,
        },
        "recent": rows[-10:][::-1],
        "boundaries": {
            "available": [k for k, v in SOURCES.items() if v["status"] == "available"],
            "reserved": [k for k, v in SOURCES.items() if v["status"] == "reserved"],
            "note": "reserved 表示设计上留了接入位但**当前未接入**，不可对外宣称已接入",
        },
    }


__all__ = [
    "KIND_PRODUCT", "KIND_METRICS", "KIND_CORPUS", "KIND_BANNED_WORDS",
    "SOURCES", "record", "entries", "summary",
]
