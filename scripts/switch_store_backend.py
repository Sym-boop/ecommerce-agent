"""存储后端切换：JSON ⇄ MySQL/SQLite，带**逐文件深度比对**与回滚导出。

**为什么不能只跑 migrate**

切存储最危险的不是「切不过去」，而是「**切过去了但数据悄悄少了/变了**」：
某个文件没被迁移、JSON 里的 `null` 变成字符串、中文被截断、浮点被取整——
这些都不会报错，只会在几天后表现为「某条素材不见了」。

所以这个脚本的每一档都做**双向核对**：

    迁移前：JSON 文件 -> 快照（内容 + 条数 + 哈希）
    迁移后：后端读出 -> 与快照逐文件深度比对（== 而非只看条数）
    回滚时：后端读出 -> 写回 data/rollback_<ts>/ -> 再比对一次

**用法**

    python scripts/switch_store_backend.py check       # 连通性 + 当前后端 + 可迁移文件
    python scripts/switch_store_backend.py to-mysql    # 迁移并逐文件比对
    python scripts/switch_store_backend.py verify      # 当前后端 vs JSON 全量比对
    python scripts/switch_store_backend.py rollback    # MySQL -> data/rollback_<ts>/（不动现网）

切换本身靠环境变量 `STORE_BACKEND`，代码里不需要任何改动（见 store_backend.py 的说明）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
os.chdir(_ROOT)

# 独立脚本必须自己加载 .env：store_backend 只读 os.getenv，
# 不加载就会用默认空密码 → 连不上 → **静默回退 JSON**（第一次就是这么踩的）
try:
    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env", override=False)
except Exception:  # noqa: BLE001
    pass

DATA = _ROOT / "data"


def _json_files() -> list[Path]:
    """参与迁移的 JSON 文件。

    **只包含业务真的通过 store_backend 读写的文件**：
    顶层 `data/*.json`、`data/history/*.json`、`data/metrics/*.json`。

    刻意排除：
      - `data/synthetic/`：规模压测的合成数据（17MB，没有业务含义）
      - `data/rollback_*/`：回滚导出
      - `data/reports/`：报告产物，不参与运行时读写
      - `data/raw|processed/`：由业务模块按固定路径直接读，不走存储后端

    为什么不用后端自带的 `migrate_from_json()`：它**递归扫描整个 data/**
    且遇到已存在就跳过 —— 既会把合成数据灌进库，也无法覆盖旧数据。
    """
    files = sorted(DATA.glob("*.json"))
    files += sorted((DATA / "history").glob("*.json"))
    files += sorted((DATA / "metrics").glob("*.json"))
    return [p for p in files if p.is_file()]


def _name_of(path: Path) -> str:
    """后端里的文档名：相对 data/ 的 posix 路径。"""
    return path.relative_to(DATA).as_posix()


def _hash(obj) -> str:
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]


def _count(obj) -> int:
    if isinstance(obj, list):
        return len(obj)
    if isinstance(obj, dict):
        return len(obj)
    return 0


def snapshot() -> dict[str, dict]:
    """把当前 JSON 文件做成快照：内容 + 条数 + 哈希。"""
    snap = {}
    for p in _json_files():
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️ {p.name} 解析失败：{exc}")
            continue
        snap[_name_of(p)] = {"obj": obj, "count": _count(obj), "hash": _hash(obj)}
    return snap


def compare(backend, snap: dict[str, dict]) -> tuple[int, int]:
    """后端读出 vs 快照逐文件比对，返回 (一致数, 不一致数)。"""
    ok = bad = 0
    print(f"  {'文件':<28}{'条数':>8}{'哈希':>14}  结果")
    print("  " + "-" * 62)
    for name, meta in sorted(snap.items()):
        try:
            got = backend.read(name)
        except Exception as exc:  # noqa: BLE001
            print(f"  {name:<28}{meta['count']:>8}{meta['hash']:>14}  ❌ 读取异常：{exc}")
            bad += 1
            continue
        if got is None:
            print(f"  {name:<28}{meta['count']:>8}{meta['hash']:>14}  ❌ 后端没有这个文件")
            bad += 1
            continue
        if got == meta["obj"]:
            print(f"  {name:<28}{_count(got):>8}{_hash(got):>14}  ✅ 一致")
            ok += 1
        else:
            same_count = _count(got) == meta["count"]
            note = "条数相同但内容不同" if same_count else f"条数不同（{_count(got)} vs {meta['count']}）"
            print(f"  {name:<28}{_count(got):>8}{_hash(got):>14}  ❌ {note}")
            bad += 1
    return ok, bad


def cmd_check() -> int:
    from app.common import store_backend

    info = store_backend.backend_info()
    print("=== 当前存储后端 ===")
    print(f"  {json.dumps(info, ensure_ascii=False)}")
    print(f"\n=== 可迁移 JSON 文件（{len(_json_files())} 个）===")
    total = 0
    for p in _json_files():
        try:
            n = _count(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            n = -1
        total += max(0, n)
        print(f"  {p.name:<28}{n:>8} 条  {p.stat().st_size/1024:>8.1f} KB")
    print(f"  {'合计':<28}{total:>8} 条")

    print("\n=== MySQL 连通性 ===")
    cfg = {
        "host": os.getenv("MYSQL_HOST", "127.0.0.1"),
        "port": int(os.getenv("MYSQL_PORT", "3306")),
        "user": os.getenv("MYSQL_USER", "root"),
        "password": os.getenv("MYSQL_PASSWORD", ""),
        "database": os.getenv("MYSQL_DATABASE", "ecommerce_agent"),
    }
    print(f"  {cfg['user']}@{cfg['host']}:{cfg['port']}  db={cfg['database']}")
    try:
        import pymysql

        conn = pymysql.connect(host=cfg["host"], port=cfg["port"], user=cfg["user"],
                               password=cfg["password"], connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            ver = cur.fetchone()[0]
        conn.close()
        print(f"  ✅ 可连接（MySQL {ver}）")
    except Exception as exc:  # noqa: BLE001
        print(f"  ❌ 连不上：{type(exc).__name__}: {exc}")
        print("     提示：密码为空时尝试在 .env 里设置 MYSQL_PASSWORD=root")
        return 1
    return 0


def cmd_to_mysql() -> int:
    from app.common import store_backend

    print("=== 迁移前快照（JSON）===")
    snap = snapshot()
    total = sum(m["count"] for m in snap.values())
    print(f"  {len(snap)} 个文件 / {total} 条")

    os.environ["STORE_BACKEND"] = "mysql"
    store_backend.reset_backend()
    be = store_backend.get_backend()
    desc = be.describe()
    print(f"\n=== 目标后端 ===\n  {json.dumps(desc, ensure_ascii=False)}")
    if desc.get("backend") != "mysql":
        print("\n❌ 没有切到 MySQL —— 通常是连不上后**静默回退**了 JSON。")
        print("   先跑 `python scripts/switch_store_backend.py check` 看连通性。")
        return 1

    print("\n=== 执行迁移（逐文件覆盖写）===")
    written = failed = 0
    for name, meta in sorted(snap.items()):
        try:
            be.write(name, meta["obj"])       # 覆盖写：MySQL 里已有的旧数据会被替换
            written += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  ❌ {name}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"  写入 {written} 个，失败 {failed} 个")

    print("\n=== 逐文件深度比对（后端读出 vs 迁移前快照）===")
    ok, bad = compare(be, snap)
    print(f"\n  一致 {ok} 个 / 不一致 {bad} 个")

    if bad == 0:
        print("\n✅ 迁移完成且**逐文件内容一致**。")
        print("   切换生效：在 .env 里设 STORE_BACKEND=mysql 后重启后端。")
        print("   回滚：把 STORE_BACKEND 改回 json（JSON 文件未被改动）。")
        return 0
    print("\n❌ 存在不一致，**不要切换**。JSON 文件未被改动，可直接回退。")
    return 1


def cmd_verify() -> int:
    from app.common import store_backend

    be = store_backend.get_backend()
    print(f"=== 校验：{json.dumps(be.describe(), ensure_ascii=False)} vs data/*.json ===")
    snap = snapshot()
    ok, bad = compare(be, snap)
    print(f"\n  一致 {ok} 个 / 不一致 {bad} 个")
    return 0 if bad == 0 else 1


def cmd_rollback() -> int:
    """把后端当前内容导出到 data/rollback_<ts>/，并逐文件比对。"""
    from app.common import store_backend

    be = store_backend.get_backend()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = DATA / f"rollback_{ts}"
    out.mkdir(parents=True, exist_ok=True)
    print(f"=== 导出到 {out.relative_to(_ROOT)} ===")

    snap = snapshot()
    ok = bad = 0
    for name in sorted(snap):
        obj = be.read(name)
        if obj is None:
            print(f"  ❌ {name}：后端无此文件")
            bad += 1
            continue
        (out / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        if obj == snap[name]["obj"]:
            print(f"  ✅ {name}")
            ok += 1
        else:
            print(f"  ⚠️ {name}：与当前 JSON 不同（已导出，需人工比对）")
            bad += 1

    print(f"\n  导出 {ok} 个 / 差异 {bad} 个")
    print("\n回滚步骤：")
    print(f"  1. 停服务")
    print(f"  2. 备份现有 data/*.json")
    print(f"  3. 用 {out.relative_to(_ROOT)}/ 下的文件覆盖 data/*.json")
    print(f"  4. .env 设 STORE_BACKEND=json 后启动")
    print("  （JSON 文件在迁移过程中从未被修改，所以正常回滚只需改回环境变量）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "to-mysql", "verify", "rollback"])
    args = ap.parse_args()
    return {"check": cmd_check, "to-mysql": cmd_to_mysql,
            "verify": cmd_verify, "rollback": cmd_rollback}[args.cmd]()


if __name__ == "__main__":
    sys.exit(main())
