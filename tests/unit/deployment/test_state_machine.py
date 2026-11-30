"""Table-driven tests of ``next_state`` (the deployment state machine)."""

import pytest

from neuronix.clusters.domain import Condition, Reason, WorkloadObservation
from neuronix.core.errors import InvalidRequestError
from neuronix.deployment.domain import DeploymentState as S
from neuronix.deployment.domain import Timeouts, Transition, next_state, validate_slug

T = Timeouts(scheduling_seconds=60, loading_seconds=600, degraded_grace_seconds=30, drain_seconds=5)


def obs(*, exists=True, running=0, ready=0, scheduled=0, conditions=()) -> WorkloadObservation:  # type: ignore[no-untyped-def]
    return WorkloadObservation(
        exists=exists,
        desired_replicas=2,
        scheduled=scheduled,
        running=running,
        ready=ready,
        conditions=tuple(conditions),
    )


def step(state, o, *, serving=0, min_ready=2, elapsed=0.0) -> Transition | None:  # type: ignore[no-untyped-def]
    return next_state(
        state=state,
        obs=o,
        serving=serving,
        min_ready=min_ready,
        timeouts=T,
        elapsed_seconds=elapsed,
    )


CRASH = Condition(Reason.CRASH_LOOP, "exited 1")
OOM = Condition(Reason.OOM_KILLED, "out of memory")
UNSCHED = Condition(Reason.UNSCHEDULABLE, "0/3 nodes have GPUs")
PULL = Condition(Reason.IMAGE_PULL_ERROR, "pull denied")
FETCHING = Condition(Reason.FETCHING_ARTIFACT, "downloading model weights")
FETCH_FAILED = Condition(Reason.ARTIFACT_FETCH_ERROR, "fetcher exited 3")


@pytest.mark.parametrize(
    ("state", "o", "kw", "expected"),
    [
        # SCHEDULING
        (S.SCHEDULING, obs(), {}, None),
        (S.SCHEDULING, obs(scheduled=1), {"elapsed": 59}, None),
        (S.SCHEDULING, obs(running=1), {}, Transition(S.LOADING)),
        (S.SCHEDULING, obs(conditions=[CRASH]), {}, Transition(S.FAILED, "CrashLoop", "exited 1")),
        (
            S.SCHEDULING,
            obs(conditions=[UNSCHED]),
            {"elapsed": 61},
            Transition(S.FAILED, "Unschedulable", "0/3 nodes have GPUs"),
        ),
        (
            S.SCHEDULING,
            obs(conditions=[PULL]),
            {"elapsed": 61},
            Transition(S.FAILED, "ImagePullError", "pull denied"),
        ),
        (
            S.SCHEDULING,
            obs(conditions=[UNSCHED]),
            {"elapsed": 30},
            None,
        ),  # still within the timeout
        (
            S.SCHEDULING,
            obs(),
            {"elapsed": 61},
            Transition(S.FAILED, "SchedulingTimeout", "no replica started in time"),
        ),
        (S.SCHEDULING, obs(exists=False), {"elapsed": 5}, None),  # apply not effective yet: wait
        # downloading weights is loading work: it gets the loading budget, not the scheduling one
        (S.SCHEDULING, obs(conditions=[FETCHING]), {"elapsed": 61}, None),
        (
            S.SCHEDULING,
            obs(conditions=[FETCHING]),
            {"elapsed": 601},
            Transition(S.FAILED, "FetchingArtifact", "downloading model weights"),
        ),
        (
            S.SCHEDULING,
            obs(conditions=[FETCH_FAILED]),
            {"elapsed": 1},
            Transition(S.FAILED, "ArtifactFetchError", "fetcher exited 3"),
        ),  # a failed fetch is not retried: fail now
        # LOADING: running is not ready
        (S.LOADING, obs(running=2), {"serving": 0}, None),
        (
            S.LOADING,
            obs(running=2, ready=2),
            {"serving": 1},
            None,
        ),  # probes pass but model not verified on both
        (S.LOADING, obs(running=2, ready=2), {"serving": 2}, Transition(S.READY)),
        (S.LOADING, obs(running=2, ready=2), {"serving": 1, "min_ready": 1}, Transition(S.READY)),
        (
            S.LOADING,
            obs(running=1, conditions=[OOM]),
            {},
            Transition(S.FAILED, "OOMKilled", "out of memory"),
        ),
        (
            S.LOADING,
            obs(running=1),
            {"elapsed": 601},
            Transition(S.FAILED, "LoadTimeout", "the model did not become ready in time"),
        ),
        (S.LOADING, obs(running=1), {"elapsed": 599}, None),
        # READY
        (S.READY, obs(running=2, ready=2), {"serving": 2}, None),
        (
            S.READY,
            obs(running=2, ready=1),
            {"serving": 1},
            Transition(S.DEGRADED, "ReplicasUnavailable", "1 of 2 required replicas serve"),
        ),
        (
            S.READY,
            obs(running=0),
            {"serving": 0},
            Transition(S.DEGRADED, "ReplicasUnavailable", "0 of 2 required replicas serve"),
        ),
        # DEGRADED
        (S.DEGRADED, obs(running=1, ready=1), {"serving": 1}, None),
        (S.DEGRADED, obs(running=2, ready=2), {"serving": 2}, Transition(S.READY)),
        (S.DEGRADED, obs(running=0), {"serving": 0, "elapsed": 29}, None),
        (
            S.DEGRADED,
            obs(running=0),
            {"serving": 0, "elapsed": 31},
            Transition(S.FAILED, "NoReadyReplicas", "no replica has served for too long"),
        ),
        (
            S.DEGRADED,
            obs(running=1),
            {"serving": 1, "elapsed": 9999},
            None,
        ),  # one replica still serves: never FAILED
        # the workload vanished while we thought it was fine: re-apply it
        (
            S.READY,
            obs(exists=False),
            {},
            Transition(S.PENDING, "WorkloadMissing", "the workload disappeared; re-applying"),
        ),
        (
            S.LOADING,
            obs(exists=False),
            {},
            Transition(S.PENDING, "WorkloadMissing", "the workload disappeared; re-applying"),
        ),
        (
            S.DEGRADED,
            obs(exists=False),
            {},
            Transition(S.PENDING, "WorkloadMissing", "the workload disappeared; re-applying"),
        ),
    ],
)
def test_transitions(
    state: S, o: WorkloadObservation, kw: dict, expected: Transition | None
) -> None:  # type: ignore[type-arg]
    assert step(state, o, **kw) == expected


@pytest.mark.parametrize("state", [S.PENDING, S.FAILED, S.TERMINATING, S.TERMINATED])
def test_states_the_observation_cannot_move(state: S) -> None:
    for o in (obs(), obs(running=2, ready=2), obs(exists=False), obs(conditions=[CRASH])):
        assert step(state, o, serving=2, elapsed=10**6) is None


def test_a_running_container_alone_never_makes_a_deployment_ready() -> None:
    """Spec 4.3: running is not ready."""
    t = step(S.LOADING, obs(running=2, ready=2, scheduled=2), serving=0)
    assert t is None


def test_timeouts_parse_and_validate() -> None:
    assert Timeouts.from_dict({"loading_seconds": 3600}).loading_seconds == 3600
    assert Timeouts.from_dict({}) == Timeouts()
    with pytest.raises(InvalidRequestError, match="unknown"):
        Timeouts.from_dict({"nope": 1})
    with pytest.raises(InvalidRequestError, match="positive"):
        Timeouts.from_dict({"loading_seconds": 0})


@pytest.mark.parametrize("slug", ["qwen3-8b", "a", "x" * 63])
def test_valid_slugs(slug: str) -> None:
    assert validate_slug(slug) == slug


@pytest.mark.parametrize("slug", ["", "-x", "Qwen", "a_b", "a.b", "x" * 64])
def test_invalid_slugs(slug: str) -> None:
    with pytest.raises(InvalidRequestError):
        validate_slug(slug)
