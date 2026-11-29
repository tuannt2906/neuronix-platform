"""Job handlers. Phase 1 registers only ``noop``; real handlers arrive with their features."""

from collections.abc import Mapping

from neuronix.core.logging import get_logger
from neuronix.workers.domain import Job
from neuronix.workers.ports import JobHandler

_log = get_logger(__name__)


class NoopHandler:
    """Succeeds immediately. Used to verify the queue end to end (smoke tests, health drills)."""

    kind = "noop"

    async def handle(self, job: Job) -> None:
        _log.info("noop_job_handled", job_id=job.id)


def default_handlers() -> Mapping[str, JobHandler]:
    handlers: list[JobHandler] = [NoopHandler()]
    return {h.kind: h for h in handlers}
