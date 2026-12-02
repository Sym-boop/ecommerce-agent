"""Prometheus 指标导出（文本格式）。

**为什么不直接上 prometheus_client**

要的是**可被 Prometheus 抓取**的文本格式，不是完整 SDK。自己渲染有两点好处：
1. 依赖少（本来项目就轻）；
2. 指标口径完全可控 —— 只暴露我真正会看的那些，不产生一堆没人用的 collector。

**暴露什么（都是"出问题时会看"的）**

| 指标 | 说明 |
|---|---|
| `app_info` | 版本 / 存储后端 / 向量后端（信息型，固定为 1） |
| `app_uptime_seconds` | 进程运行时长（重启能立刻看出来） |
| `http_requests_total{method,path,status}` | 请求量与状态码分布 |
| `http_request_duration_ms{quantile}` | 延迟分位（summary 形式） |
| `capability_*{capability}` | 各能力调用/失败/**降级**次数与延迟（含 RAG、LLM） |
| `milvus_breaker_open` / `_trips` | 依赖熔断状态 |
| `banned_words_total` / `_with_basis` | 词表规模与依据覆盖率 |
| `store_documents` | 当前存储后端里的文档数（切库后能看出数据在不在） |

**刻意不做的**：HTTP 路径直接当 label 会把 `/ads/AD-123` 变成无穷多时间序列。
所以路由 label 用**模板化路径**（`/api/v1/ads/{ad_id}`），由调用方传进来。
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict, deque
from typing import Any

_START = time.time()
_LOCK = threading.Lock()

# (method, path_template, status) -> count
_HTTP_COUNTS: dict[tuple[str, str, str], int] = defaultdict(int)
# path_template -> [durations_ms]
_HTTP_LAT: dict[str, list[float]] = defaultdict(list)
_MAX_SAMPLES = 2000      # 单路由最多保留的延迟样本，防止内存无界增长

# 近期请求（用于窗口化错误率）。只保留状态码与时间戳，不记路径，
# 内存开销小；上限 20000 条，约覆盖数分钟的流量。
_RECENT: "deque[tuple[float, int]]" = deque(maxlen=20000)
_WINDOW_DEFAULT = 60.0


def observe_request(method: str, path: str, status: int, ms: float) -> None:
    """记录一次请求（由中间件调用）。"""
    with _LOCK:
        _HTTP_COUNTS[(method.upper(), path or "/", str(status))] += 1
        bucket = _HTTP_LAT[path or "/"]
        if len(bucket) >= _MAX_SAMPLES:
            del bucket[: _MAX_SAMPLES // 2]     # 丢一半，保留近期
        bucket.append(round(float(ms), 2))
        _RECENT.append((time.time(), int(status)))


def _quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(q * (len(s) - 1)))))
    return s[k]


def _esc(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _line(lines: list[str], name: str, value: Any, labels: dict[str, str] | None = None,
          help_text: str = "", mtype: str = "gauge") -> None:
    if help_text:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {mtype}")
    if labels:
        body = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items())
        lines.append(f"{name}{{{body}}} {value}")
    else:
        lines.append(f"{name} {value}")


def render_prometheus() -> str:
    """渲染 Prometheus 文本格式（content-type: text/plain; version=0.0.4）。"""
    lines: list[str] = []

    # ---- 进程信息 ----
    from app.common import store_backend

    try:
        backend = store_backend.backend_info().get("backend", "unknown")
    except Exception:  # noqa: BLE001
        backend = "unknown"
    vector_backend = (os.getenv("VECTOR_BACKEND", "milvus") or "milvus").strip().lower()
    version = os.getenv("APP_VERSION", "dev")

    lines.append(f'app_info{{version="{_esc(version)}",store="{_esc(backend)}",'
                 f'vector="{_esc(vector_backend)}"}} 1')
    lines.append("# HELP app_uptime_seconds 进程运行时长（秒）")
    lines.append("# TYPE app_uptime_seconds gauge")
    lines.append(f"app_uptime_seconds {round(time.time() - _START, 1)}")

    # ---- HTTP ----
    with _LOCK:
        http_counts = dict(_HTTP_COUNTS)
        http_lat = {k: list(v) for k, v in _HTTP_LAT.items()}

    lines.append("# HELP http_requests_total HTTP 请求总数")
    lines.append("# TYPE http_requests_total counter")
    for (method, path, status), n in sorted(http_counts.items()):
        lines.append(f'http_requests_total{{method="{_esc(method)}",'
                     f'path="{_esc(path)}",status="{_esc(status)}"}} {n}')

    if http_lat:
        lines.append("# HELP http_request_duration_ms HTTP 请求延迟（毫秒，按路由）")
        lines.append("# TYPE http_request_duration_ms summary")
        for path, samples in sorted(http_lat.items()):
            for q in (0.5, 0.95, 0.99):
                lines.append(f'http_request_duration_ms{{path="{_esc(path)}",'
                             f'quantile="{q}"}} {_quantile(samples, q)}')
            lines.append(f'http_request_duration_ms_count{{path="{_esc(path)}"}} {len(samples)}')

    # ---- 业务能力（来自 metrics 模块）----
    try:
        from app.common import metrics as biz

        snap = biz.snapshot()
        caps = snap.get("capabilities") or {}
        if caps:
            lines.append("# HELP capability_calls_total 各能力调用次数")
            lines.append("# TYPE capability_calls_total counter")
            for name, c in sorted(caps.items()):
                lines.append(f'capability_calls_total{{capability="{_esc(name)}"}} {c.get("calls", 0)}')
            lines.append("# HELP capability_failures_total 各能力失败次数")
            lines.append("# TYPE capability_failures_total counter")
            for name, c in sorted(caps.items()):
                lines.append(f'capability_failures_total{{capability="{_esc(name)}"}} {c.get("failed", 0)}')
            lines.append("# HELP capability_degraded_total 各能力降级次数（**这个涨说明在兜底**）")
            lines.append("# TYPE capability_degraded_total counter")
            for name, c in sorted(caps.items()):
                lines.append(f'capability_degraded_total{{capability="{_esc(name)}"}} {c.get("degraded", 0)}')
            lines.append("# HELP capability_avg_ms 各能力平均耗时（毫秒）")
            lines.append("# TYPE capability_avg_ms gauge")
            for name, c in sorted(caps.items()):
                calls = c.get("calls", 0) or 1
                lines.append(f'capability_avg_ms{{capability="{_esc(name)}"}} '
                             f'{round(c.get("total_ms", 0) / calls, 2)}')
    except Exception:  # noqa: BLE001
        pass

    # ---- 依赖：Milvus 熔断 ----
    try:
        from app.common import milvus_cli

        state = milvus_cli._get_instance().breaker_state()
        lines.append("# HELP milvus_breaker_open 熔断是否打开（1=打开，走降级）")
        lines.append("# TYPE milvus_breaker_open gauge")
        lines.append(f"milvus_breaker_open {1 if state.get('open') else 0}")
        lines.append("# HELP milvus_breaker_trips 熔断累计触发次数")
        lines.append("# TYPE milvus_breaker_trips counter")
        lines.append(f"milvus_breaker_trips {int(state.get('trips') or 0)}")
    except Exception:  # noqa: BLE001
        lines.append("# milvus state unavailable")

    # ---- 风控词表 ----
    try:
        from app.common import banned_words

        st = banned_words.status()
        lines.append("# HELP banned_words_total 违禁词条数")
        lines.append("# TYPE banned_words_total gauge")
        lines.append(f"banned_words_total {int(st.get('total') or st.get('categorized_count') or 0)}")
        lines.append("# HELP banned_words_with_basis 标注了法条依据的条数")
        lines.append("# TYPE banned_words_with_basis gauge")
        lines.append(f"banned_words_with_basis {int(st.get('with_basis_count') or 0)}")
    except Exception:  # noqa: BLE001
        pass

    # ---- 存储 ----
    try:
        info = store_backend.backend_info()
        docs = info.get("documents")
        if docs is not None:
            lines.append("# HELP store_documents 存储后端中的文档数")
            lines.append("# TYPE store_documents gauge")
            lines.append(f"store_documents {int(docs)}")
    except Exception:  # noqa: BLE001
        pass

    return "\n".join(lines) + "\n"


def reset() -> None:
    """清空 HTTP 指标（测试用）。"""
    with _LOCK:
        _HTTP_COUNTS.clear()
        _HTTP_LAT.clear()


__all__ = ["observe_request", "render_prometheus", "reset", "rates", "reset_recent"]

def rates(window_seconds: float = _WINDOW_DEFAULT) -> dict[str, Any]:
    """窗口内的请求量/错误率。告警演练用它算「最近 60 秒」而不是累计值。

    为什么不能只看累计：累计计数永远单调递增，一次抖动会被稀释到看不见，
    而且永远"恢复"不了 —— 告警就会一直亮着。
    """
    now = time.time()
    cutoff = now - max(1.0, float(window_seconds))
    with _LOCK:
        # deque 是按时间追加的，从右往左找到窗口边界即可
        recent = [(ts, st) for ts, st in reversed(_RECENT) if ts >= cutoff]
    total = len(recent)
    errors = sum(1 for _ts, st in recent if st >= 400)
    server_errors = sum(1 for _ts, st in recent if st >= 500)
    return {
        "window_seconds": float(window_seconds),
        "requests": total,
        "errors": errors,
        "server_errors": server_errors,
        "error_ratio": round(errors / total, 4) if total else 0.0,
        "server_error_ratio": round(server_errors / total, 4) if total else 0.0,
        "rps": round(total / float(window_seconds), 3) if window_seconds else 0.0,
    }


def reset_recent() -> None:
    """清空窗口样本（告警演练的准备工作）。"""
    with _LOCK:
        _RECENT.clear()
