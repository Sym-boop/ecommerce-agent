"""备份与恢复演练：**没演练过的备份等于没有备份**。

**为什么单独写这个**

项目里数据分三块，任何一块丢了都不可逆：

| 数据 | 位置 | 丢了的后果 |
|---|---|---|
| 业务文档 | MySQL `documents` 表（或 `data/*.json`） | 素材/审批/版本链全没了 |
| 运行时文件 | `data/history/`、`data/metrics/`、`data/media/` | 历史与投放效果断档 |
| 配置与密钥 | `.env`（**不备份，单独走密钥管理**） | —— |

"备份脚本能跑"不等于"能恢复"。所以这个脚本的核心不是 `tar`，而是**恢复验证**：

    backup → 解包到临时目录 → 逐文件比对 sha256 + 记录条数 → 报告是否一致

**不做的事**（写清楚边界，避免误以为它能兜住一切）：
- 不备份 `.env`（密钥不该进备份包）
- 不做异地/跨可用区（生产要靠对象存储版本化或云备份）
- 默认不做破坏性演练（`--destructive` 才会把数据目录挪走再还原，风险自担）

用法：
    python scripts/backup_restore_drill.py backup                # 只备份
    python scripts/backup_restore_drill.py drill                 # 备份 + 解包校验（安全）
    python scripts/backup_restore_drill.py drill --destructive    # 真删再还原（危险，仅本地）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
DATA = _ROOT / "data"
BACKUPS = _ROOT / "backups"

# 参与备份的目录（相对 data/）。
#
# **这份清单是被演练打脸之后改的**：第一版只备份了 history/metrics/media/stores，
# 把 raw/processed/samples 当成"git 里有，不用备"。破坏性演练一跑就发现：
#   - data/raw/forbidden_words.txt 没了 → **违禁词库丢**（fail-closed 风控直接失效）
#   - data/processed/copy_processed.json 没了 → RAG 语料丢（检索退化成空参考）
#   - data/samples/* 没了 → 文档解析/图片向量的演示素材丢
# 结论：**"git 里有"不等于"恢复时不需要"** —— 备份要按"服务运行依赖什么"来划，
# 而不是按"代码仓库里有没有"来划。
#
# 刻意排除：
#   synthetic/    规模压测的合成数据（17MB，可再生）
#   rollback_*/   回滚导出（本身是备份的备份）
#   reports/      报告产物（跑脚本可再生）
#   provenance.jsonl 溯源日志（只追加，可选；如需合规留痕应单独归档）
_INCLUDE_DIRS = ["history", "metrics", "media", "stores",
                 "raw", "processed", "samples"]
_INCLUDE_TOP_JSON = True          # data/*.json


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _count_records(path: Path) -> int | None:
    """JSON 文件返回条数；其它返回 None（媒体文件等）。"""
    if path.suffix.lower() != ".json":
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if isinstance(obj, (list, dict)):
        return len(obj)
    return None


def collect_targets() -> list[Path]:
    """要备份的文件清单。"""
    targets: list[Path] = []
    if _INCLUDE_TOP_JSON:
        targets += sorted(p for p in DATA.glob("*.json") if p.is_file())
    for d in _INCLUDE_DIRS:
        base = DATA / d
        if base.exists():
            targets += sorted(p for p in base.rglob("*") if p.is_file())
    return targets


def do_backup(tag: str = "") -> tuple[Path, Path]:
    """打包并生成清单（manifest.json：每个文件的 sha256 与条数）。"""
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{tag}" if tag else "")
    archive = BACKUPS / f"data_{ts}.tar.gz"
    manifest_path = BACKUPS / f"data_{ts}.manifest.json"

    targets = collect_targets()
    if not targets:
        raise RuntimeError("没有可备份的文件（data/ 为空？）")

    manifest = {"created_at": datetime.now().isoformat(timespec="seconds"),
                "root": str(_ROOT), "files": {}}
    t0 = time.time()
    for p in targets:
        rel = p.relative_to(DATA).as_posix()
        manifest["files"][rel] = {
            "sha256": _sha256(p),
            "bytes": p.stat().st_size,
            "records": _count_records(p),
        }
    with tarfile.open(archive, "w:gz") as tar:
        for p in targets:
            tar.add(p, arcname=p.relative_to(DATA).as_posix())
    elapsed = time.time() - t0

    manifest["archive"] = archive.name
    manifest["file_count"] = len(targets)
    manifest["total_bytes"] = sum(m["bytes"] for m in manifest["files"].values())
    manifest["backup_seconds"] = round(elapsed, 2)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"✅ 备份完成：{archive.name}")
    print(f"   文件 {len(targets)} 个 / {manifest['total_bytes']/1024/1024:.1f} MB / 耗时 {elapsed*1000:.0f}ms")
    return archive, manifest_path


def verify_archive(archive: Path, manifest_path: Path) -> bool:
    """解包到临时目录，逐文件比对 sha256 与条数。"""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="dsh_restore_"))
    ok = bad = 0
    missing: list[str] = []
    t0 = time.time()
    try:
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(tmp)          # 本地演练，路径都是自己打出来的
        restore_seconds = time.time() - t0

        print(f"\n=== 恢复校验（解包到临时目录，约 {restore_seconds:.2f}s）===")
        print(f"  {'文件':<40}{'字节':>10}{'条数':>8}  结果")
        print("  " + "-" * 74)
        for rel, meta in sorted(manifest["files"].items()):
            p = tmp / rel
            if not p.exists():
                print(f"  {rel:<40}{meta['bytes']:>10}{'':>8}  ❌ 缺失")
                missing.append(rel)
                bad += 1
                continue
            digest = _sha256(p)
            count = _count_records(p)
            same = digest == meta["sha256"]
            count_ok = (meta.get("records") is None) or (count == meta["records"])
            if same and count_ok:
                print(f"  {rel:<40}{p.stat().st_size:>10}{str(count or ''):>8}  ✅")
                ok += 1
            else:
                note = "内容哈希不同" if not same else f"条数不同（{count} vs {meta['records']}）"
                print(f"  {rel:<40}{p.stat().st_size:>10}{str(count or ''):>8}  ❌ {note}")
                bad += 1

        print(f"\n  一致 {ok} / 异常 {bad}")
        total_bytes = manifest["total_bytes"]
        print(f"  **RTO 估算**：解包 + 校验 {restore_seconds:.2f}s，"
              f"数据量 {total_bytes/1024/1024:.1f} MB")
        return bad == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def destructive_drill() -> bool:
    """真删再还原：把 data/ 挪走 → 从备份恢复 → 校验。

    **只在本地、且有全新备份时用。** 一旦备份是坏的，这一步会真的丢数据。
    """
    archive, manifest = do_backup(tag="destructive")
    print("\n⚠️ 破坏性演练：data/ 将被改名为 data_lost_<ts>/，然后从备份还原")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    lost = _ROOT / f"data_lost_{ts}"
    shutil.move(str(DATA), str(lost))
    print(f"  原数据已挪到 {lost.name}/")
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            tar.extractall(DATA)
        print("  已从备份还原到 data/")
        ok = verify_archive(archive, manifest)
        if ok:
            print("\n✅ 破坏性演练通过：可以从零恢复。")
            print(f"   演练用的旧数据在 {lost.name}/，确认无误后可删除。")
        else:
            print(f"\n❌ 校验未通过！原数据仍在 {lost.name}/，请人工处理。")
        return ok
    except Exception as exc:  # noqa: BLE001
        print(f"\n❌ 还原失败：{exc}")
        print(f"   原数据仍在 {lost.name}/，请把它改回 data/ 以恢复服务。")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["backup", "drill"])
    ap.add_argument("--destructive", action="store_true", help="真删再还原（危险）")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    print("=" * 78)
    print("备份 / 恢复演练")
    print("=" * 78)

    if args.cmd == "backup":
        do_backup(args.tag)
        return 0

    if args.destructive:
        return 0 if destructive_drill() else 1

    archive, manifest = do_backup(args.tag)
    ok = verify_archive(archive, manifest)
    print("\n" + ("✅ 备份可恢复（逐文件哈希 + 条数一致）" if ok else "❌ 备份不可恢复，请排查"))
    print("   下一步（可选）：`--destructive` 做真删再还原演练（仅本地）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
