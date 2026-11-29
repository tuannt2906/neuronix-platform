# Deployment State Machine

`READY` means the model has been **verified as serving**. A running container is not enough: the readiness probe must pass **and** `RuntimeAdapter.check_serving` must succeed. See [`../component-design.md`](../component-design.md) §8 for the state table.

```mermaid
stateDiagram-v2
    [*] --> PENDING: POST /api/v1/deployments

    PENDING --> SCHEDULING: validated + fit OK + ClusterAdapter.apply
    PENDING --> FAILED: InvalidSpec / NoFit / ClusterUnavailable

    SCHEDULING --> LOADING: engine container running
    SCHEDULING --> FAILED: Unschedulable / ImagePullError / ArtifactFetchError / timeout

    LOADING --> READY: min_ready replicas ready AND check_serving OK
    LOADING --> FAILED: CrashLoop / OOMKilled / LoadTimeout

    READY --> DEGRADED: ready replicas below min_ready
    DEGRADED --> READY: recovered
    DEGRADED --> FAILED: zero ready beyond grace period

    READY --> PENDING: spec updated (new generation)
    DEGRADED --> PENDING: spec updated (new generation)
    FAILED --> PENDING: spec updated (new generation)

    PENDING --> TERMINATING: DELETE
    SCHEDULING --> TERMINATING: DELETE
    LOADING --> TERMINATING: DELETE
    READY --> TERMINATING: DELETE (drain from router first)
    DEGRADED --> TERMINATING: DELETE
    FAILED --> TERMINATING: DELETE

    TERMINATING --> TERMINATED: ClusterAdapter confirms deletion
    TERMINATED --> [*]
```

**Notes**

- Each transition appends a `deployment_events` row with `from_state`, `to_state`, `reason_code`, `message` and `observed_at`.
- The timeouts (`scheduling_timeout`, `loading_timeout`, `degraded_grace`) are set per deployment, and default from `ControllerSettings`. Large models need long `loading_timeout` values, so defaults are configurable per GPU class.
- **Routing never reads `deployments.state`.** It only reads `deployment_endpoints.ready`. So `READY → PENDING` on a spec update does **not** drop traffic.
- On a spec update of a `READY` deployment, the old revision keeps serving until the new revision is `READY`. This is the rolling update delegated to the K8s Deployment strategy. The state shown is the state of the **latest generation**, and `serving_generation` is tracked separately.
