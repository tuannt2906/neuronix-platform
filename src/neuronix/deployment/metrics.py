"""Fleet metrics exported by the worker: deployments per state and cluster reachability."""

from collections.abc import Mapping

from prometheus_client import CollectorRegistry, Gauge

from neuronix.deployment.domain import DeploymentState


class DeploymentMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.deployments = Gauge(
            "neuronix_deployments", "Deployments by state", ["state"], registry=registry
        )
        self.cluster_up = Gauge(
            "neuronix_cluster_up",
            "1 when the controller can reach the cluster, 0 when it cannot",
            ["cluster"],
            registry=registry,
        )
        for state in DeploymentState:
            self.deployments.labels(state.value).set(0)

    def observe_states(self, counts: Mapping[DeploymentState, int]) -> None:
        for state in DeploymentState:
            if state is not DeploymentState.TERMINATED:  # terminated ones are no longer tracked
                self.deployments.labels(state.value).set(counts.get(state, 0))

    def observe_cluster(self, cluster: str, up: bool) -> None:
        self.cluster_up.labels(cluster).set(1 if up else 0)
