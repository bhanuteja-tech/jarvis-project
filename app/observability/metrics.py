"""Lightweight Prometheus-compatible HTTP metrics registry (stdlib only).

Avoids label cardinality explosion by normalizing dynamic route paths
(UUIDs, numeric IDs, run IDs) and never records PII, headers, or query params.
"""

from __future__ import annotations

import re
from collections import defaultdict
from threading import Lock

_UUID_RE = re.compile(
    r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_NUMERIC_ID_RE = re.compile(r"/\d+(?=/|$)")
_RUN_ID_RE = re.compile(r"^(/api/runs/)[^/]+")

_BUCKETS: tuple[float, ...] = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def normalize_path(path: str) -> str:
    clean = path.split("?", 1)[0]
    clean = _UUID_RE.sub("/{id}", clean)
    clean = _RUN_ID_RE.sub(r"\1{run_id}", clean)
    clean = _NUMERIC_ID_RE.sub("/{id}", clean)
    return clean[:120]


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = Lock()
        self._requests: dict[tuple[str, str, int], int] = defaultdict(int)
        self._latency_sum: dict[str, float] = defaultdict(float)
        self._latency_count: dict[str, int] = defaultdict(int)
        self._latency_buckets: dict[tuple[str, float], int] = defaultdict(int)
        self._rate_limited: int = 0
        self._errors: int = 0

    def record_request(self, method: str, path: str, status_code: int, duration_s: float) -> None:
        route = normalize_path(path)
        method_u = method.upper()
        with self._lock:
            self._requests[(method_u, route, int(status_code))] += 1
            self._latency_sum[route] += duration_s
            self._latency_count[route] += 1
            for bucket in _BUCKETS:
                if duration_s <= bucket:
                    self._latency_buckets[(route, bucket)] += 1
            if status_code == 429:
                self._rate_limited += 1
            if status_code >= 500:
                self._errors += 1

    def render_prometheus(self) -> str:
        lines: list[str] = [
            "# HELP jarvis_http_requests_total Total HTTP requests processed.",
            "# TYPE jarvis_http_requests_total counter",
        ]
        with self._lock:
            for (method, route, code), count in sorted(self._requests.items()):
                safe_route = route.replace('"', "")
                lines.append(
                    f'jarvis_http_requests_total{{method="{method}",route="{safe_route}",'
                    f'status="{code}"}} {count}'
                )
            lines.append("# HELP jarvis_http_errors_total Total HTTP 5xx responses.")
            lines.append("# TYPE jarvis_http_errors_total counter")
            lines.append(f"jarvis_http_errors_total {self._errors}")

            lines.append("# HELP jarvis_rate_limited_total Total HTTP 429 responses.")
            lines.append("# TYPE jarvis_rate_limited_total counter")
            lines.append(f"jarvis_rate_limited_total {self._rate_limited}")

            lines.append(
                "# HELP jarvis_http_request_duration_seconds HTTP request duration histogram."
            )
            lines.append("# TYPE jarvis_http_request_duration_seconds histogram")
            for route in sorted(self._latency_count):
                safe_route = route.replace('"', "")
                for bucket in _BUCKETS:
                    c = self._latency_buckets.get((route, bucket), 0)
                    lines.append(
                        f'jarvis_http_request_duration_seconds_bucket{{route="{safe_route}",'
                        f'le="{bucket}"}} {c}'
                    )
                total = self._latency_count[route]
                lines.append(
                    f'jarvis_http_request_duration_seconds_bucket{{route="{safe_route}",'
                    f'le="+Inf"}} {total}'
                )
                lines.append(
                    f'jarvis_http_request_duration_seconds_sum{{route="{safe_route}"}} '
                    f"{self._latency_sum[route]:.6f}"
                )
                lines.append(
                    f'jarvis_http_request_duration_seconds_count{{route="{safe_route}"}} {total}'
                )
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._requests.clear()
            self._latency_sum.clear()
            self._latency_count.clear()
            self._latency_buckets.clear()
            self._rate_limited = 0
            self._errors = 0


metrics_registry = MetricsRegistry()

__all__ = ["MetricsRegistry", "metrics_registry", "normalize_path"]
