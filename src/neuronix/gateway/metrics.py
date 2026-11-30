"""Inference metrics measured at the gateway (client-perceived latency; ADR-0013)."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

_LATENCY = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)
_TPOT = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1)


class InferenceMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.requests = Counter(
            "neuronix_requests_total",
            "Inference requests",
            ["model", "endpoint", "status"],
            registry=registry,
        )
        self.duration = Histogram(
            "neuronix_request_duration_seconds",
            "End-to-end latency",
            ["model", "endpoint"],
            buckets=_LATENCY,
            registry=registry,
        )
        self.ttft = Histogram(
            "neuronix_ttft_seconds",
            "Time to first token (streaming)",
            ["model"],
            buckets=_LATENCY,
            registry=registry,
        )
        self.tpot = Histogram(
            "neuronix_tpot_seconds",
            "Time per output token",
            ["model"],
            buckets=_TPOT,
            registry=registry,
        )
        self.tokens = Counter(
            "neuronix_tokens_total", "Tokens processed", ["model", "direction"], registry=registry
        )
        self.inflight = Gauge(
            "neuronix_inflight_requests", "Requests being served", ["model"], registry=registry
        )
        self.quota_rejections = Counter(
            "neuronix_quota_rejections_total",
            "Requests refused by a quota",
            ["kind"],
            registry=registry,
        )
        self.auth_rejections = Counter(
            "neuronix_gateway_auth_rejections_total",
            "Requests refused for authentication or permission reasons",
            ["code"],
            registry=registry,
        )
        self.upstream_errors = Counter(
            "neuronix_upstream_errors_total",
            "Failures talking to model endpoints",
            ["reason"],
            registry=registry,
        )
