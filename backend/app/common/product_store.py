"""商品目录（选品 / 自定义商品）。

「广告生成」页第一步让用户选择商品：既可从内置商品清单中挑选，也可自定义商品。
本模块以 `data/raw/our_products.csv` 作为初始数据源，并支持把自定义商品落盘到
`data/products.json`（进程重启后仍可见）。

对外函数：
    list_products()                       列出全部商品（内置 + 自定义）
    get_product(product_id)               按 id 取回商品
    add_product(name, category, ...)      新增自定义商品（内存 + 落盘）
"""
from __future__ import annotations

import csv
import threading
import uuid
from pathlib import Path

from app.common import json_store

_ROOT = Path(__file__).resolve().parents[3]
_CSV_PATH = _ROOT / "data" / "raw" / "our_products.csv"
# 生成的样例商品单独一个文件：不混进原始目录，来源才追得清
_CSV_EXTRA = _ROOT / "data" / "raw" / "our_products_extra.csv"
# 数据文件名（相对 data/）：读写统一走 json_store，以复用存储后端与测试隔离
_STORE_FILE = "products.json"

_LOCK = threading.Lock()
_LOADED = False
_PRODUCTS: list[dict] = []


def _slug(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum() or ch in "-_")[:24]


def _read_catalog_csv(path: Path, default_source: str) -> list[dict]:
    """读一个商品目录 CSV。

    `source` 列由文件提供（生成样例是 `sample_catalog`），缺省用 `default_source`。
    卖点列按逗号拆开——前端要展示卖点，只有一个类目名太空。
    """
    if not path.exists():
        return []
    items: list[dict] = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            if not name:
                continue
            sku = (row.get("sku") or "").strip()
            category = (row.get("category") or "通用").strip() or "通用"
            price = (row.get("price") or "").strip()
            raw_points = (row.get("sell_points") or "").strip()
            points = [s.strip() for s in raw_points.replace("，", ",").split(",") if s.strip()]
            items.append({
                "id": sku or f"P-{_slug(name)}",
                "sku": sku,
                "name": name,
                "category": category,
                "price": float(price) if price else None,
                "sell_points": points or [category],
                "source": (row.get("source") or default_source).strip() or default_source,
            })
    return items


def _load_catalog() -> list[dict]:
    """内置商品清单 = 原始目录 + 生成样例（后者带 source=sample_catalog 标记）。"""
    return (_read_catalog_csv(_CSV_PATH, "catalog")
            + _read_catalog_csv(_CSV_EXTRA, "sample_catalog"))


def _load_custom() -> list[dict]:
    """读取用户自定义商品（落盘文件不存在时返回空）。"""
    raw = json_store.read_json(_STORE_FILE, [])
    items: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get("name"):
            items.append({
                "id": item.get("id") or f"P-{_slug(item['name'])}",
                "sku": item.get("sku", ""),
                "name": item["name"],
                "category": item.get("category") or "通用",
                "price": item.get("price"),
                "sell_points": item.get("sell_points") or [],
                "source": "custom",
            })
    return items


def _ensure_loaded() -> None:
    global _LOADED
    if _LOADED:
        return
    with _LOCK:
        if _LOADED:
            return
        _PRODUCTS.extend(_load_catalog())
        # 自定义商品放前面，便于用户快速找到刚新增的商品
        _PRODUCTS[:0] = _load_custom()
        _LOADED = True


def _flush_custom() -> None:
    """把自定义商品写回 data/products.json（经 json_store，支持存储后端与测试隔离）。"""
    custom = [p for p in _PRODUCTS if p.get("source") == "custom"]
    json_store.write_json(_STORE_FILE, custom)


def list_products() -> list[dict]:
    """返回全部商品（自定义在前，内置在后）。"""
    _ensure_loaded()
    with _LOCK:
        return list(_PRODUCTS)


def get_product(product_id: str) -> dict | None:
    _ensure_loaded()
    with _LOCK:
        return next((p for p in _PRODUCTS if p["id"] == product_id), None)


def add_product(name: str, category: str = "通用",
                sell_points: list[str] | None = None,
                price: float | None = None) -> dict:
    """新增自定义商品（重名则返回已存在的商品，避免重复）。"""
    _ensure_loaded()
    name = (name or "").strip()
    if not name:
        raise ValueError("商品名称不能为空")
    with _LOCK:
        existing = next((p for p in _PRODUCTS if p["name"] == name), None)
        if existing is not None:
            return existing
        record = {
            "id": f"CUS-{uuid.uuid4().hex[:8]}",
            "sku": "",
            "name": name,
            "category": (category or "通用").strip() or "通用",
            "price": price,
            "sell_points": [s for s in (sell_points or []) if s],
            "source": "custom",
        }
        _PRODUCTS.insert(0, record)
        _flush_custom()
        return record

def search_products(q: str = "", category: str = "", page: int = 1,
                    page_size: int = 20) -> dict:
    """分页 + 关键词 + 类目筛选。

    `q` 同时匹配名称、类目与卖点（大小写不敏感）——运营通常按"类目"或"用途"搜，
    而不是记得 SKU。
    """
    items = list_products()
    cat = (category or "").strip()
    if cat:
        items = [p for p in items if (p.get("category") or "") == cat]

    kw = (q or "").strip().lower()
    if kw:
        def hit(p: dict) -> bool:
            blob = " ".join([
                str(p.get("name") or ""),
                str(p.get("category") or ""),
                str(p.get("sku") or ""),
                " ".join(p.get("sell_points") or []),
            ]).lower()
            return kw in blob
        items = [p for p in items if hit(p)]

    total = len(items)
    size = max(1, min(int(page_size or 20), 100))
    page_no = max(1, int(page or 1))
    start = (page_no - 1) * size
    window = items[start:start + size]
    return {
        "items": window,
        "total": total,
        "page": page_no,
        "page_size": size,
        "has_more": start + size < total,
        "categories": list_categories(),
    }


def list_categories() -> list[dict]:
    """类目清单 + 数量（前端筛选下拉用），按数量降序。"""
    counter: dict[str, int] = {}
    for p in list_products():
        c = (p.get("category") or "通用").strip() or "通用"
        counter[c] = counter.get(c, 0) + 1
    return [{"name": k, "count": v}
            for k, v in sorted(counter.items(), key=lambda x: (-x[1], x[0]))]

