"""Pure rendering: ``WorkloadSpec`` + ``ClusterProfile`` -> Kubernetes manifests (ADR-0009).

No I/O here, so every object is covered by golden-style tests and a changed profile or spec shows up
as a diff. Everything cluster-specific comes from the profile; nothing is hard-coded.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from neuronix.clusters.domain import ApplyError, Reason, WorkloadRef
from neuronix.clusters.profile import ClusterProfile
from neuronix.runtimes.domain import ImageRef, ProbeSpec, WorkloadSpec

MANAGED = "app.kubernetes.io/managed-by"
L_DEPLOYMENT = "neuronix.io/deployment-id"
L_GENERATION = "neuronix.io/generation"
L_TEMPLATE_HASH = "neuronix.io/template-hash"
L_NAME = "neuronix.io/name"
L_ENGINE = "neuronix.io/engine"
ENGINE = "engine"
FETCHER = "model-fetcher"
MODEL_ROOT = "/models"  # where the fetcher writes; the engine mounts the same volume at mount_path
PRESTOP_SLEEP_SECONDS = 5  # lets the router withdraw the endpoint before the engine stops


def resource_name(deployment_id: str) -> str:
    """A DNS-1123 name unique per deployment (slugs are only unique within a project)."""
    return "nx-" + deployment_id.lower().replace("_", "-")


@dataclass(frozen=True)
class Rendered:
    name: str
    namespace: str
    deployment: dict[str, Any]
    service: dict[str, Any]
    pdb: dict[str, Any] | None
    route: dict[str, Any] | None  # Ingress or HTTPRoute, for the non-service-dns modes


@dataclass(frozen=True)
class TemplateState:
    """What the cluster already runs: the pod template's content hash and the generation at which
    that template last changed. A change that leaves the template alone (a replica count) keeps the
    old value, so no pod restarts; the Deployment's own annotation tracks the latest generation."""

    hash: str
    generation: int


def template_state(deployment: dict[str, Any] | None) -> TemplateState | None:
    if not deployment:
        return None
    meta = deployment.get("spec", {}).get("template", {}).get("metadata", {})
    digest = meta.get("annotations", {}).get(L_TEMPLATE_HASH)
    generation = meta.get("labels", {}).get(L_GENERATION)
    if digest is None or generation is None:
        return None
    return TemplateState(digest, int(generation))


def _hash(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:16]


def selector(ref: WorkloadRef) -> dict[str, str]:
    return {MANAGED: "neuronix", L_DEPLOYMENT: ref.deployment_id}


def _probe(p: ProbeSpec) -> dict[str, Any]:
    return {
        "httpGet": {"path": p.path, "port": p.port},
        "initialDelaySeconds": p.initial_delay_seconds,
        "periodSeconds": p.period_seconds,
        "timeoutSeconds": p.timeout_seconds,
        "failureThreshold": p.failure_threshold,
    }


def _toleration(t: Any) -> dict[str, Any]:
    out = {
        "key": t.key,
        "operator": t.operator,
        "value": t.value,
        "effect": t.effect,
        "tolerationSeconds": t.toleration_seconds,
    }
    return {k: v for k, v in out.items() if v is not None}


def _cache_volume(profile: ClusterProfile, version_id: str) -> dict[str, Any]:
    cache = profile.spec.model_storage.cache if profile.spec.model_storage else None
    if cache is None or cache.type == "emptyDir":
        empty: dict[str, Any] = {}
        if cache and cache.size_limit:
            empty["sizeLimit"] = cache.size_limit
        return {"name": "model-cache", "emptyDir": empty}
    if cache.type == "hostPath":
        return {
            "name": "model-cache",
            "hostPath": {
                "path": f"{(cache.host_path or '').rstrip('/')}/{version_id}",
                "type": "DirectoryOrCreate",
            },
        }
    raise ApplyError(
        Reason.INVALID_SPEC,
        "modelStorage.cache.type 'pvc' is not supported yet (use emptyDir or hostPath)",
    )


def render_workload(
    spec: WorkloadSpec,
    ref: WorkloadRef,
    profile: ClusterProfile,
    *,
    fetcher_image: ImageRef | None,
    previous: TemplateState | None = None,
) -> Rendered:
    p = profile.spec
    assert p.namespaces is not None  # guaranteed by the kubernetes profile validation
    ns = p.namespaces.workloads
    name = resource_name(ref.deployment_id)
    registry = p.images.registry
    labels = {
        **p.defaults.extra_labels,
        MANAGED: "neuronix",
        L_DEPLOYMENT: ref.deployment_id,
        L_NAME: spec.name,
        L_ENGINE: spec.engine,
        **spec.labels,
    }
    annotations = dict(p.defaults.extra_annotations)

    # ---- scheduling, from the logical GPU class ------------------------------------------
    gpu = profile.gpu_class(spec.resources.gpu_class) if spec.resources.gpu_class else None
    if spec.resources.gpu_class and gpu is None:
        raise ApplyError(
            Reason.INVALID_SPEC, f"the cluster has no GPU class {spec.resources.gpu_class!r}"
        )
    limits: dict[str, str] = {}
    requests: dict[str, str] = {}
    if spec.resources.gpu_count > 0 and gpu is not None:
        limits[gpu.resource_name] = str(spec.resources.gpu_count)
    if spec.resources.memory:
        limits["memory"] = requests["memory"] = spec.resources.memory
    if spec.resources.cpu:
        requests["cpu"] = spec.resources.cpu

    # ---- volumes ------------------------------------------------------------------------
    volumes: list[dict[str, Any]] = []
    engine_mounts: list[dict[str, Any]] = []
    init_containers: list[dict[str, Any]] = []
    if spec.model_source is not None:
        src = spec.model_source
        storage = p.model_storage
        if storage is None or not storage.credentials_secret:
            raise ApplyError(
                Reason.INVALID_SPEC,
                "modelStorage.credentialsSecret is required to fetch model weights",
            )
        if fetcher_image is None:
            raise ApplyError(
                Reason.INVALID_SPEC, "no model fetcher image is configured (runtimes.fetcher)"
            )
        volumes.append(_cache_volume(profile, src.version_id))
        engine_mounts.append({"name": "model-cache", "mountPath": src.mount_path, "readOnly": True})

        def secret_key(key: str) -> dict[str, Any]:
            return {"secretKeyRef": {"name": storage.credentials_secret, "key": key}}

        init_containers.append(
            {
                "name": FETCHER,
                "image": fetcher_image.render(registry),
                "args": ["model-fetch", src.artifact_uri, MODEL_ROOT, "--digest", src.digest or ""],
                "env": [
                    {"name": "NEURONIX__STORAGE__ENDPOINT_URL", "value": storage.artifact_endpoint},
                    {"name": "NEURONIX__STORAGE__ACCESS_KEY_REF", "value": "env://S3_ACCESS_KEY"},
                    {"name": "NEURONIX__STORAGE__SECRET_KEY_REF", "value": "env://S3_SECRET_KEY"},
                    {"name": "S3_ACCESS_KEY", "valueFrom": secret_key("S3_ACCESS_KEY")},
                    {"name": "S3_SECRET_KEY", "valueFrom": secret_key("S3_SECRET_KEY")},
                ],
                "volumeMounts": [{"name": "model-cache", "mountPath": MODEL_ROOT}],
            }
        )
    if spec.resources.shm_size:
        volumes.append(
            {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": spec.resources.shm_size}}
        )
        engine_mounts.append({"name": "shm", "mountPath": "/dev/shm"})  # noqa: S108 - a container path

    # ---- the engine container -----------------------------------------------------------
    engine: dict[str, Any] = {
        "name": ENGINE,
        "image": spec.image.render(registry),
        "args": list(spec.args),
        "env": [{"name": k, "value": v} for k, v in spec.env],
        "ports": [{"name": port.name, "containerPort": port.container_port} for port in spec.ports],
        "startupProbe": _probe(spec.probes.startup),
        "readinessProbe": _probe(spec.probes.readiness),
        "livenessProbe": _probe(spec.probes.liveness),
        "lifecycle": {"preStop": {"exec": {"command": ["sleep", str(PRESTOP_SLEEP_SECONDS)]}}},
    }
    if spec.command:
        engine["command"] = list(spec.command)
    if limits or requests:
        engine["resources"] = {k: v for k, v in (("limits", limits), ("requests", requests)) if v}
    if engine_mounts:
        engine["volumeMounts"] = engine_mounts

    pod_spec: dict[str, Any] = {
        "containers": [engine],
        "terminationGracePeriodSeconds": spec.termination_grace_seconds,
    }
    if init_containers:
        pod_spec["initContainers"] = init_containers
    if volumes:
        pod_spec["volumes"] = volumes
    if gpu is not None:
        if gpu.node_selector:
            pod_spec["nodeSelector"] = dict(gpu.node_selector)
        if gpu.tolerations:
            pod_spec["tolerations"] = [_toleration(t) for t in gpu.tolerations]
        if gpu.runtime_class_name:
            pod_spec["runtimeClassName"] = gpu.runtime_class_name
    if p.images.pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": s} for s in p.images.pull_secrets]
    if p.defaults.pod_security_context:
        pod_spec["securityContext"] = dict(p.defaults.pod_security_context)
    if p.defaults.priority_class_name:
        pod_spec["priorityClassName"] = p.defaults.priority_class_name

    meta = {"name": name, "namespace": ns, "labels": labels, "annotations": annotations}
    meta = {k: v for k, v in meta.items() if v}
    template_hash = _hash({"spec": pod_spec, "labels": labels, "annotations": annotations})
    template_generation = (
        previous.generation if previous and previous.hash == template_hash else spec.generation
    )
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        # the latest generation applied; the pods only restart when the template itself changed
        "metadata": {**meta, "annotations": {**annotations, L_GENERATION: str(spec.generation)}},
        "spec": {
            "replicas": spec.replicas,
            "revisionHistoryLimit": 2,
            "selector": {"matchLabels": selector(ref)},
            # surging GPU pods needs spare GPUs, so replace in place: one down, then one up
            "strategy": {
                "type": "RollingUpdate",
                "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
            },
            "template": {
                "metadata": {
                    "labels": {**labels, L_GENERATION: str(template_generation)},
                    "annotations": {**annotations, L_TEMPLATE_HASH: template_hash},
                },
                "spec": pod_spec,
            },
        },
    }

    # ---- exposure ------------------------------------------------------------------------
    mode = p.exposure.mode
    http_port = spec.http_port
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": dict(meta),
        "spec": {
            "selector": selector(ref),
            "ports": [{"name": "http", "port": http_port, "targetPort": "http"}],
            **({"clusterIP": "None"} if mode == "service-dns" else {}),
        },
    }
    route: dict[str, Any] | None = None
    if mode == "ingress":
        route = {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "Ingress",
            "metadata": dict(meta),
            "spec": {
                **(
                    {"ingressClassName": p.exposure.ingress_class_name}
                    if p.exposure.ingress_class_name
                    else {}
                ),
                "rules": [
                    {
                        "host": host_for(profile, name),
                        "http": {
                            "paths": [
                                {
                                    "path": "/",
                                    "pathType": "Prefix",
                                    "backend": {
                                        "service": {"name": name, "port": {"name": "http"}}
                                    },
                                }
                            ]
                        },
                    }
                ],
                **(
                    {
                        "tls": [
                            {
                                "hosts": [host_for(profile, name)],
                                "secretName": p.exposure.tls.secret_name,
                            }
                        ]
                    }
                    if p.exposure.tls.secret_name
                    else {}
                ),
            },
        }
    elif mode == "gateway-api":
        gw = p.exposure.gateway_ref
        assert gw is not None
        route = {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": "HTTPRoute",
            "metadata": dict(meta),
            "spec": {
                "parentRefs": [{"name": gw.name, "namespace": gw.namespace}],
                "hostnames": [host_for(profile, name)],
                "rules": [{"backendRefs": [{"name": name, "port": http_port}]}],
            },
        }
    pdb = None
    if spec.replicas > 1:
        pdb = {
            "apiVersion": "policy/v1",
            "kind": "PodDisruptionBudget",
            "metadata": dict(meta),
            "spec": {"maxUnavailable": 1, "selector": {"matchLabels": selector(ref)}},
        }
    return Rendered(name, ns, deployment, service, pdb, route)


def host_for(profile: ClusterProfile, name: str) -> str:
    """Host name of a deployment on a remote-exposure cluster."""
    assert profile.spec.exposure.base_domain
    return f"{name}.{profile.spec.exposure.base_domain}"


def remote_url(profile: ClusterProfile, name: str) -> str:
    scheme = "https" if profile.spec.exposure.tls.secret_name else "http"
    return f"{scheme}://{host_for(profile, name)}"
