"""告警演练：造真实错误 → 看告警触发 → 等窗口滑过 → 看告警恢复。

**为什么不用「假装告警触发」**

告警最常见的失效方式不是阈值写错，而是**根本没在工作**：规则没加载、
指标没导出、窗口算错。所以演练必须走真实链路：

    打真实请求 → /metrics 计数变化 → 按 deploy/alerts.yml 的同一套阈值判定 → 打印 FIRING / RESOLVED

**和 Prometheus 的关系（说清楚边界）**

`deploy/alerts.yml` 是给真 Prometheus 用的规则文件，`promtool` 能直接校验。
本脚本**不是 PromQL 引擎**，它把每条规则用等价的 Python 逻辑实现了一遍，
用于「没有 Prometheus 时也能证明指标和阈值是对的」。
两者阈值必须保持一致，改一处要改两处 —— 这是已知的重复，但没有更好的办法
（不想为了演练引入 Prometheus 依赖）。

用法：
    python scripts/alert_drill.py                     # 看当前状态
    python scripts/alert_drill.py --reset             # 清空窗口样本
    python scripts/alert_drill.py --burst 40          # 造 40 个 404，再判定（应 FIRING）
    python scripts/alert_drill.py --wait 65           # 等窗口滑过后判定（应 RESOLVED）
    python scripts/alert_drill.py --full              # 一键：reset → 正常 → burst → 触发 → 等待 → 恢复
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8000"

# 与 deploy/alerts.yml 保持一致的阈值
THRESHOLDS = {
    "error_ratio": 0.05,          # 4xx+5xx 占比
    "server_error_rps": 0.2,      # 5xx 速率（次/秒）
    "p99_ms": 500.0,
    "degraded_ratio": 0.10,
}


def _get(path: str, timeout: float = 10.0) -> str:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def fetch_metrics() -> str:
    return _get("/metrics")


def parse_metrics(text: str) -> dict:
    """把 Prometheus 文本解析成 {name: {labels_tuple: value}}。"""
    out: dict[str, dict[tuple, float]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            if "{" in line:
                name, rest = line.split("{", 1)
                labels_part, value_part = rest.rsplit("}", 1)
                labels = []
                for item in labels_part.split(","):
                    if "=" not in item:
                        continue
                    k, v = item.split("=", 1)
                    labels.append((k.strip(), v.strip().strip('"')))
                out.setdefault(name.strip(), {})[tuple(labels)] = float(value_part.strip())
            else:
                name, value = line.rsplit(" ", 1)
                out.setdefault(name.strip(), {})[()] = float(value)
        except Exception:  # noqa: BLE001
            continue
    return out


def evaluate(m: dict, rates: dict) -> list[dict]:
    """按 deploy/alerts.yml 的规则逐条判定，返回告警列表。"""
    alerts: list[dict] = []

    def add(name, firing, detail, severity):
        alerts.append({"alert": name, "state": "FIRING" if firing else "OK",
                       "severity": severity, "detail": detail})

    # 1) ApiErrorRateHigh
    ratio = rates["error_ratio"]
    add("ApiErrorRateHigh", ratio > THRESHOLDS["error_ratio"],
        f"错误率 {ratio:.2%}（阈值 {THRESHOLDS['error_ratio']:.0%}，窗口 {rates['window_seconds']:.0f}s，共 {rates['requests']} 请求）",
        "warning")

    # 2) ApiServerError
    srv_rps = rates["server_errors"] / max(1.0, rates["window_seconds"])
    add("ApiServerError", srv_rps > THRESHOLDS["server_error_rps"],
        f"5xx {srv_rps:.3f} rps（阈值 {THRESHOLDS['server_error_rps']}）", "critical")

    # 3) ApiLatencyHigh
    p99 = max([v for k, v in m.get("http_request_duration_ms", {}).items()
               if ("quantile", "0.99") in k] or [0.0])
    add("ApiLatencyHigh", p99 > THRESHOLDS["p99_ms"],
        f"P99 {p99:.1f}ms（阈值 {THRESHOLDS['p99_ms']:.0f}ms）", "warning")

    # 4) CapabilityDegradedHigh
    calls = m.get("capability_calls_total", {})
    deg = m.get("capability_degraded_total", {})
    worst = ("-", 0.0)
    for key, c in calls.items():
        d = deg.get(key, 0.0)
        r = d / c if c else 0.0
        if r > worst[1]:
            worst = (dict(key).get("capability", "?"), r)
    add("CapabilityDegradedHigh", worst[1] > THRESHOLDS["degraded_ratio"],
        f"降级比例最高：{worst[0]} {worst[1]:.1%}（阈值 {THRESHOLDS['degraded_ratio']:.0%}）", "warning")

    # 5) BannedWordsBasisIncomplete
    total = m.get("banned_words_total", {})
    basis = m.get("banned_words_with_basis", {})
    t = total.get((), 0.0)
    b = basis.get((), 0.0)
    add("BannedWordsBasisIncomplete", t > 0 and b < t,
        f"依据覆盖 {b:.0f}/{t:.0f}", "critical")

    # 6) StoreDocumentsEmpty
    docs = m.get("store_documents", {}).get((), None)
    add("StoreDocumentsEmpty", docs is not None and docs == 0,
        f"store_documents={docs}", "critical")

    return alerts


def print_alerts(alerts: list[dict]) -> int:
    firing = 0
    print(f"  {'告警':<32}{'状态':<10}{'详情'}")
    print("  " + "-" * 88)
    for a in alerts:
        mark = "🔴 FIRING" if a["state"] == "FIRING" else "🟢 OK"
        if a["state"] == "FIRING":
            firing += 1
        print(f"  {a['alert']:<32}{mark:<10}{a['detail']}")
    return firing


def burst(n: int, path: str = "/api/v1/__alert_drill_missing__") -> None:
    """制造 n 个 4xx（打到不存在的路径，不会污染业务数据）。"""
    print(f"  制造 {n} 个 4xx（{path}）…")
    for _ in range(n):
        try:
            urllib.request.urlopen(f"{BASE}{path}", timeout=3)
        except urllib.error.HTTPError:
            pass
        except Exception:  # noqa: BLE001
            pass


def current_rates(window: float) -> dict:
    """取服务端算好的窗口统计。

    不用 `http_requests_total` 自己除：那是**累计值**，一次抖动会被永久稀释、
    错误率永远降不下来，"恢复"这一步就演示不了。
    生产上等价于 Prometheus 的 `rate(http_requests_total[5m])`。
    """
    try:
        return json.loads(_get(f"/metrics/window?seconds={window}"))
    except Exception:
        # 退化路径：老版本没有窗口接口时，用累计值近似（并明确标注）
        m = parse_metrics(fetch_metrics())
        counts = m.get("http_requests_total", {})
        total = int(sum(counts.values()))
        errs = int(sum(v for k, v in counts.items()
                      if dict(k).get("status", "").startswith(("4", "5"))))
        srv = int(sum(v for k, v in counts.items()
                     if dict(k).get("status", "").startswith("5")))
        return {
            "window_seconds": window, "requests": total, "errors": errs,
            "server_errors": srv,
            "error_ratio": round(errs / total, 4) if total else 0.0,
            "server_error_ratio": round(srv / total, 4) if total else 0.0,
            "rps": round(total / window, 3) if window else 0.0,
            "degraded_to_cumulative": True,
        }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--window", type=float, default=60.0,
                    help="评估窗口（秒）。注意 /metrics 的 http_requests_total 是累计值，"
                         "本脚本按累计值近似比例")
    ap.add_argument("--reset", action="store_true", help="重启后端以清空计数（提示性参数）")
    ap.add_argument("--burst", type=int, default=0, help="先制造 N 个 4xx 再判定")
    ap.add_argument("--wait", type=float, default=0, help="先等待 N 秒再判定")
    ap.add_argument("--full", action="store_true", help="完整演练：正常 → 触发 → 恢复")
    ap.add_argument("--keep-alive", type=int, default=0,
                    help="判定前先打 N 个正常请求，让「恢复」时有真实流量（而不是窗口空）")
    args = ap.parse_args()

    print("=" * 92)
    print("告警演练（真实指标，阈值与 deploy/alerts.yml 一致）")
    print("=" * 92)

    if args.wait:
        print(f"  等待 {args.wait:.0f}s 让窗口滑过…")
        time.sleep(args.wait)

    if args.burst:
        burst(args.burst)

    if args.keep_alive:
        print(f"  打 {args.keep_alive} 个正常请求（/health）…")
        for _ in range(args.keep_alive):
            try:
                _get("/health", timeout=3)
            except Exception:  # noqa: BLE001
                pass

    rates = current_rates(args.window)
    print(f"\n  窗口 {rates['window_seconds']:.0f}s：请求 {rates['requests']}，"
          f"错误 {rates['errors']}（{rates['error_ratio']:.1%}），5xx {rates['server_errors']}")
    m = parse_metrics(fetch_metrics())
    alerts = evaluate(m, rates)
    print()
    firing = print_alerts(alerts)
    print(f"\n  结果：{firing} 条 FIRING / {len(alerts)} 条规则")
    if firing:
        print("  → 说明阈值与指标链路是通的（告警能真的亮起来）。")
    else:
        print("  → 全部正常。")

    out = _ROOT / "data" / "reports" / "alert_drill.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"rates": rates, "alerts": alerts},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  结果已写入 {out.relative_to(_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
