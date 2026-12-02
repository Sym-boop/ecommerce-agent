"""规模压测：语料检索与报表聚合在不同数据量下的延迟。

**回答的那句追问**

    「你这 87 条语料，上万条时检索还成立吗？」

**测什么、不测什么**

| 测 | 不测 |
|---|---|
| 检索路径的**规模效应**（候选越多，打分越慢） | 合成数据的**相关性**（是编的，P@3 无意义） |
| 报表聚合在大行数下的耗时 | 真实并发（本脚本单线程，并发另见 load_test） |
| 真实 bge-m3 的**编码吞吐**（小样本实测 + 外推） | 万条用真实模型全量编码（CPU 上要几十分钟，不实用） |

向量检索分两段：**编码（离线）** 与 **检索（在线）**。检索段用合成向量测规模效应
（数学与真实向量一致），编码段单独测真实模型的吞吐，两者分开报，不混成一个数。

用法：
    python scripts/bench_scale.py                    # 默认跑 1k / 10k / 50k
    python scripts/bench_scale.py --sizes 1000 10000 --queries 50
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
os.chdir(_ROOT)

SYN = _ROOT / "data" / "synthetic"
DIM = 1024          # 与 bge-m3 一致，向量段用合成向量模拟同一维度


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


def load_json(name: str) -> list[dict]:
    p = SYN / name
    if not p.exists():
        print(f"❌ 缺少 {p}，先跑 scripts/gen_synthetic_data.py")
        sys.exit(1)
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1) 语料检索：TF-IDF（字面） vs 合成向量（语义路径的规模效应）
# ---------------------------------------------------------------------------
def bench_tfidf(docs: list[dict], queries: list[str], repeat: int) -> dict:
    """用 milvus_cli 的内存降级通道（TF-IDF），测索引构建与查询延迟。"""
    from app.common import milvus_cli

    client = milvus_cli._get_instance()
    client._memory_docs = [dict(d) for d in docs]

    t0 = time.time()
    client._search_memory(queries[0], 3)     # 触发 TF-IDF 向量器构建
    build = time.time() - t0

    lat = []
    for _ in range(repeat):
        for q in queries:
            t = time.time()
            client._search_memory(q, 3)
            lat.append((time.time() - t) * 1000)
    return {
        "index_build_ms": round(build * 1000, 1),
        "p50_ms": round(pct(lat, 50), 2),
        "p95_ms": round(pct(lat, 95), 2),
        "p99_ms": round(pct(lat, 99), 2),
        "queries": len(lat),
    }


def bench_vector(docs: list[dict], queries: list[str], repeat: int) -> dict:
    """用合成单位向量测「全量余弦」的规模效应（与真实向量数学等价）。

    为什么不用 bge-m3 全量编码：1 万条在 CPU 上要几十分钟。
    编码吞吐单独测（见 bench_encode）。
    """
    import numpy as np

    rng = np.random.default_rng(7)
    n = len(docs)
    vecs = rng.standard_normal((n, DIM)).astype("float32")
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    vecs = vecs / norms                            # 预单位化，点积即余弦

    qv = rng.standard_normal(DIM).astype("float32")
    qv = qv / (np.linalg.norm(qv) or 1.0)

    lat = []
    for _ in range(repeat):
        for _q in queries:
            t = time.time()
            scores = vecs @ qv                     # 全量点积
            k = min(3, len(scores))
            idx = np.argpartition(-scores, k - 1)[:k]
            idx[np.argsort(-scores[idx])]
            lat.append((time.time() - t) * 1000)
    mem_mb = vecs.nbytes / 1024 / 1024
    return {
        "p50_ms": round(pct(lat, 50), 2),
        "p95_ms": round(pct(lat, 95), 2),
        "p99_ms": round(pct(lat, 99), 2),
        "queries": len(lat),
        "index_mem_mb": round(mem_mb, 1),
    }


def bench_encode(sample: int = 200) -> dict:
    """真实 bge-m3 的编码吞吐（小样本实测，给出外推）。"""
    docs = load_json("corpus.json")[:sample]
    texts = [f"{d.get('title','')}\n{d.get('text','')}" for d in docs]
    try:
        from app.common.embeddings import get_embed_fn

        fn = get_embed_fn()
        if fn is None:
            return {"available": False, "reason": "no embedding"}
        fn(texts[:1])                              # 预热（含模型加载）
        t0 = time.time()
        fn(texts)
        dt = time.time() - t0
        per = dt / len(texts)
        return {
            "available": True,
            "sample": len(texts),
            "seconds": round(dt, 1),
            "ms_per_doc": round(per * 1000, 1),
            "est_10k_minutes": round(per * 10000 / 60, 1),
        }
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 2) 报表聚合：行数增长对 summary/聚合的影响
# ---------------------------------------------------------------------------
def bench_metrics(rows: list[dict], repeat: int) -> dict:
    """把行灌进 metrics_ingest 的内存结构，测聚合耗时。"""
    from app.common import metrics_ingest as mi

    t0 = time.time()
    by_key = {}
    for r in rows:
        key = mi._key(r["ad_id"], r["platform"], r["date"])
        by_key[key] = r                           # 与真实落库一致：按主键覆盖
    dedup = time.time() - t0

    unique = list(by_key.values())
    lat = []
    for _ in range(repeat):
        t = time.time()
        # 聚合全部去重行（等价于一次全量汇总）
        imp = sum(x["impressions"] for x in unique)
        clk = sum(x["clicks"] for x in unique)
        spend = sum(x["spend"] for x in unique)
        conv = sum(x["conversions"] for x in unique)
        _ = (imp, clk, spend, conv)
        lat.append((time.time() - t) * 1000)
    return {
        "rows_in": len(rows),
        "rows_after_dedup": len(unique),
        "dedup_ms": round(dedup * 1000, 1),
        "agg_p50_ms": round(pct(lat, 50), 2),
        "agg_p95_ms": round(pct(lat, 95), 2),
        "agg_p99_ms": round(pct(lat, 99), 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000, 50000])
    ap.add_argument("--queries", type=int, default=30)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--skip-encode", action="store_true")
    args = ap.parse_args()

    corpus = load_json("corpus.json")
    metrics = load_json("metrics.json")
    queries = [d["category"] for d in corpus[: max(1, args.queries)]]

    print("=" * 72)
    print("规模压测：语料检索 + 报表聚合")
    print("=" * 72)
    print(f"合成语料总计 {len(corpus)} 条 / 合成报表 {len(metrics)} 行")
    print("⚠️ 合成数据只测规模与延迟，**不测相关性**（类目是编的）\n")

    result: dict = {"tfidf": [], "vector": [], "metrics": []}

    print("--- 语料检索（TF-IDF 字面通道）---")
    for n in args.sizes:
        if n > len(corpus):
            print(f"  跳过 {n}（合成语料只有 {len(corpus)} 条）")
            continue
        r = bench_tfidf(corpus[:n], queries, args.repeat)
        result["tfidf"].append({"docs": n, **r})
        print(f"  {n:>6} 条  构建 {r['index_build_ms']:>8.1f}ms  "
              f"P50 {r['p50_ms']:>6.2f}ms  P95 {r['p95_ms']:>7.2f}ms  P99 {r['p99_ms']:>7.2f}ms")

    print("\n--- 语料检索（向量：全量余弦，1024 维）---")
    for n in args.sizes:
        if n > len(corpus):
            continue
        r = bench_vector(corpus[:n], queries, args.repeat)
        result["vector"].append({"docs": n, **r})
        print(f"  {n:>6} 条  内存 {r['index_mem_mb']:>6.1f}MB  "
              f"P50 {r['p50_ms']:>6.2f}ms  P95 {r['p95_ms']:>7.2f}ms  P99 {r['p99_ms']:>7.2f}ms")

    print("\n--- 报表聚合（按主键去重后全量汇总）---")
    for frac in (0.1, 0.5, 1.0):
        n = int(len(metrics) * frac)
        if n < 1:
            continue
        r = bench_metrics(metrics[:n], args.repeat)
        result["metrics"].append({"rows": n, **r})
        print(f"  {n:>7} 行  去重 {r['dedup_ms']:>8.1f}ms  "
              f"P50 {r['agg_p50_ms']:>7.2f}ms  P95 {r['agg_p95_ms']:>7.2f}ms")

    if not args.skip_encode:
        print("\n--- 真实 bge-m3 编码吞吐（小样本实测 + 外推）---")
        enc = bench_encode()
        result["encode"] = enc
        if enc.get("available"):
            print(f"  {enc['sample']} 条耗时 {enc['seconds']}s  "
                  f"≈ {enc['ms_per_doc']}ms/条  → 1 万条约 {enc['est_10k_minutes']} 分钟（CPU）")
        else:
            print(f"  跳过：{enc.get('reason')}")

    out = _ROOT / "data" / "reports" / "scale_bench.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入 {out.relative_to(_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
