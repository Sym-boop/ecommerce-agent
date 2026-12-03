"""商品目录 API（广告生成页「选择商品 / 自定义商品」）。

    GET  /api/v1/products   商品列表（内置清单 + 自定义商品）
    POST /api/v1/products   JSON: { name, category?, sell_points?, price? } 新增自定义商品
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.common import product_store

router = APIRouter(prefix="/api/v1/products", tags=["products"])


def ok(data=None) -> dict:
    return {"code": 0, "msg": "ok", "data": data}


def fail(status: int, msg: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": status, "msg": msg})


@router.get("")
async def list_products_api():
    return ok(product_store.list_products())


@router.post("")
async def create_product_api(payload: dict | None = None):
    body = payload or {}
    name = str(body.get("name") or "").strip()
    if not name:
        return fail(400, "请填写商品名称")

    raw_points = body.get("sell_points")
    if isinstance(raw_points, list):
        sell_points = [str(s).strip() for s in raw_points if str(s).strip()]
    elif isinstance(raw_points, str):
        sell_points = [s.strip() for s in raw_points.replace("，", ",").split(",") if s.strip()]
    else:
        sell_points = []

    raw_price = body.get("price")
    try:
        price = float(raw_price) if raw_price not in (None, "") else None
    except (TypeError, ValueError):
        price = None

    product = product_store.add_product(
        name=name,
        category=str(body.get("category") or "通用").strip() or "通用",
        sell_points=sell_points,
        price=price,
    )
    return ok(product)

@router.post("/import")
async def import_products_api(payload: dict | None = None):
    """批量导入商品（CSV 文本），并登记数据来源。

    请求：`{"csv": "名称,类目,价格,卖点\n...", "source": "csv_import", "dry_run": false}`

    **为什么单独做这个接口**：选品数据的来源是面试必问点。让运营把在售商品表
    直接导进来，比"手填一个商品名"更接近真实用法；同时把「哪一批、多少条、
    什么渠道」写进溯源日志，事后能答上来。

    导入按名称去重（`add_product` 内建），返回**实际新增**条数而不是提交条数。
    """
    body = payload or {}
    raw = body.get("csv") or ""
    if not isinstance(raw, str) or not raw.strip():
        return fail(400, "请提供 CSV 文本（csv 字段）")
    source = str(body.get("source") or "csv_import").strip()
    dry_run = bool(body.get("dry_run"))

    import csv as _csv
    import io as _io

    from app.common import provenance

    rows = list(_csv.reader(_io.StringIO(raw.lstrip("\ufeff"))))
    if not rows:
        return fail(400, "CSV 为空")
    header = [c.strip().lower() for c in rows[0]]
    # 表头别名：运营导出的表通常不叫 name/category
    aliases = {
        "name": ("name", "名称", "商品名称", "标题", "title"),
        "category": ("category", "类目", "分类", "品类"),
        "price": ("price", "价格", "售价"),
        "sell_points": ("sell_points", "卖点", "商品卖点", "points"),
    }
    index: dict[str, int] = {}
    for key, names in aliases.items():
        for i, col in enumerate(header):
            if col in names:
                index[key] = i
                break
    if "name" not in index:
        return fail(400, "CSV 缺少商品名称列（name / 名称 / 商品名称 / 标题）")

    before = len(product_store.list_products())
    created: list[dict] = []
    skipped = 0
    errors: list[str] = []

    for line_no, row in enumerate(rows[1:], start=2):
        if not any(str(c).strip() for c in row):
            continue
        def cell(key: str) -> str:
            i = index.get(key)
            return str(row[i]).strip() if i is not None and i < len(row) else ""
        name = cell("name")
        if not name:
            skipped += 1
            continue
        price = None
        if cell("price"):
            try:
                price = float(cell("price").replace("¥", "").replace(",", ""))
            except ValueError:
                errors.append(f"第 {line_no} 行价格无法解析：{cell('price')}")
        points = [s.strip() for s in cell("sell_points").replace("，", ",").split(",") if s.strip()]
        if dry_run:
            created.append({"name": name, "category": cell("category") or "通用", "price": price})
            continue
        try:
            product_store.add_product(
                name=name,
                category=cell("category") or "通用",
                sell_points=points,
                price=price,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"第 {line_no} 行导入失败：{exc}")

    after = len(product_store.list_products())
    added = after - before
    if not dry_run and added:
        provenance.record(
            provenance.KIND_PRODUCT, source, count=added,
            note=f"CSV 导入：提交 {len(rows) - 1} 行，新增 {added} 条，跳过 {skipped} 条",
        )
    return ok({
        "submitted": len(rows) - 1,
        "added": added if not dry_run else len(created),
        "skipped": skipped,
        "errors": errors[:20],
        "dry_run": dry_run,
        "source": source,
        "preview": created[:20] if dry_run else [],
    })

@router.get("/search")
async def search_products_api(q: str = "", category: str = "",
                              page: int = 1, page_size: int = 20):
    """商品库分页搜索：关键词同时匹配名称/类目/卖点/SKU。

    单独一个接口而不是改 `/products`：后者被多处按"全量数组"消费，
    改返回结构会悄悄破坏调用方（这类兼容问题最典型）。
    """
    return ok(product_store.search_products(q=q, category=category,
                                            page=page, page_size=page_size))


@router.get("/categories")
async def product_categories_api():
    """类目清单与数量（前端筛选用）。"""
    return ok(product_store.list_categories())

