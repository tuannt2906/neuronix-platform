"""Process-level Prometheus metrics. Each app owns its registry, so tests never collide."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.exposition import CONTENT_TYPE_LATEST

from neuronix import __version__

METRICS_CONTENT_TYPE = CONTENT_TYPE_LATEST


class HttpMetrics:
    def __init__(self, service: str, registry: CollectorRegistry | None = None) -> None:
        self.service = service
        self.registry = registry or CollectorRegistry()
        self.requests = Counter(
            "neuronix_http_requests_total",
            "HTTP requests handled",
            ["service", "method", "route", "status"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "neuronix_http_request_duration_seconds",
            "HTTP request duration",
            ["service", "method", "route"],
            registry=self.registry,
        )
        self.inflight = Gauge(
            "neuronix_http_inflight_requests",
            "HTTP requests currently being handled",
            ["service"],
            registry=self.registry,
        )
        Gauge(
            "neuronix_build_info",
            "Build information (value is always 1)",
            ["service", "version"],
            registry=self.registry,
        ).labels(service=service, version=__version__).set(1)

    def render(self) -> bytes:
        return generate_latest(self.registry)
