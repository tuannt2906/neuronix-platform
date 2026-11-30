"""The usage event: one per inference request, emitted by the gateway, stored by the worker."""

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class UsageEvent:
    ts: datetime
    model_name: str
    endpoint: str  # "chat" | "completion" | "embedding"
    status_code: int
    duration_ms: int
    project_id: str | None = None
    api_key_id: str | None = None
    deployment_id: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_estimated: bool = False
    ttft_ms: int | None = None
    request_id: str | None = None

    def to_json(self) -> str:
        data = asdict(self)
        data["ts"] = self.ts.isoformat()
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | bytes) -> "UsageEvent":
        data: dict[str, Any] = json.loads(raw)
        data["ts"] = datetime.fromisoformat(data["ts"])
        return cls(**data)

    def to_row(self) -> dict[str, Any]:
        return asdict(self)


class UsageSink(Protocol):
    """Where the gateway sends usage events. Must never block or fail a request."""

    async def emit(self, event: UsageEvent) -> None: ...
