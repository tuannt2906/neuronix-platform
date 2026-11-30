"""A small in-process Kubernetes API server for the kubernetes adapter's tests.

It stores applied objects by path, bumps ``metadata.generation`` only when the spec changes (as a
real API server does), answers label-selector lists and lets tests script pods and nodes (there is
no Deployment controller here: tests decide what the pods look like).
"""

import json
import re
from typing import Any

import httpx


class FakeKubeApi:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.pods: list[dict[str, Any]] = []
        self.nodes: list[dict[str, Any]] = []
        self.allowed = True
        self.down = False
        self.status: dict[str, int] = {}  # "METHOD path" or "path" -> forced status
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.apply_headers: list[dict[str, str]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # ------------------------------------------------------------------ test helpers
    def add_pod(
        self,
        deployment_id: str,
        name: str,
        *,
        ip: str = "10.0.0.1",
        ready: bool = True,
        running: bool = True,
        generation: int = 1,
        node: str | None = "node-1",
        namespace: str = "models",
        conditions: list[dict[str, Any]] | None = None,
        container_state: dict[str, Any] | None = None,
        last_state: dict[str, Any] | None = None,
        init_state: dict[str, Any] | None = None,
        reason: str | None = None,
        deleting: bool = False,
    ) -> dict[str, Any]:
        pod_conditions = [{"type": "Ready", "status": "True" if ready else "False"}]
        pod_conditions += conditions or []
        pod: dict[str, Any] = {
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": {
                    "app.kubernetes.io/managed-by": "neuronix",
                    "neuronix.io/deployment-id": deployment_id,
                    "neuronix.io/generation": str(generation),
                },
            },
            "spec": {"nodeName": node} if node else {},
            "status": {
                "phase": "Running" if running else "Pending",
                "podIP": ip,
                "conditions": pod_conditions,
                "containerStatuses": [
                    {
                        "name": "engine",
                        "state": container_state
                        or (
                            {"running": {}}
                            if running
                            else {"waiting": {"reason": "PodInitializing"}}
                        ),
                        "lastState": last_state or {},
                    }
                ],
                **(
                    {"initContainerStatuses": [{"name": "model-fetcher", "state": init_state}]}
                    if init_state
                    else {}
                ),
                **({"reason": reason} if reason else {}),
            },
        }
        if deleting:
            pod["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
        self.pods.append(pod)
        return pod

    # ------------------------------------------------------------------ wire handlers
    @staticmethod
    def _matches(labels: dict[str, str], selector: str | None) -> bool:
        if not selector:
            return True
        return all(
            labels.get(k) == v for k, _, v in (p.partition("=") for p in selector.split(","))
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        params = dict(request.url.params)
        self.requests.append((method, path, params))
        if self.down:
            raise httpx.ConnectError("connection refused")
        for key in (f"{method} {path}", path):  # a status can be forced for one method or all
            if key in self.status:
                forced = self.status[key]
                return httpx.Response(forced, json={"message": f"forced {forced}"})
        selector = params.get("labelSelector")

        if path == "/version":
            return httpx.Response(200, json={"gitVersion": "v1.31.2"})
        if path == "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews":
            return httpx.Response(201, json={"status": {"allowed": self.allowed}})
        if path == "/api/v1/nodes":
            return httpx.Response(200, json={"items": self.nodes})
        if re.fullmatch(r"/api/v1/namespaces/[^/]+/pods", path):
            items = [
                p for p in self.pods if self._matches(p["metadata"].get("labels", {}), selector)
            ]
            return httpx.Response(200, json={"items": items})
        if re.fullmatch(r"/apis/apps/v1/namespaces/[^/]+/deployments", path):
            items = [
                o
                for k, o in self.objects.items()
                if k.startswith(path + "/")
                and self._matches(o["metadata"].get("labels", {}), selector)
            ]
            return httpx.Response(200, json={"items": items})

        if method == "PATCH":
            self.apply_headers.append(dict(request.headers))
            manifest = json.loads(request.content)
            existing = self.objects.get(path)
            if manifest.get("spec") is None and manifest["kind"] != "Service":
                return httpx.Response(422, json={"message": "spec is required"})
            generation = 1
            if existing is not None:
                same = existing.get("spec") == manifest.get("spec")
                generation = existing["metadata"]["generation"] + (0 if same else 1)
            stored = {**manifest, "metadata": {**manifest["metadata"], "generation": generation}}
            self.objects[path] = stored
            return httpx.Response(200 if existing else 201, json=stored)
        if method == "DELETE":
            gone = self.objects.pop(path, None)
            if gone is None:
                return httpx.Response(404, json={"message": "not found"})
            dep = gone["metadata"].get("labels", {}).get("neuronix.io/deployment-id")
            if gone["kind"] == "Deployment":
                self.pods = [
                    p
                    for p in self.pods
                    if p["metadata"]["labels"].get("neuronix.io/deployment-id") != dep
                ]
            return httpx.Response(200, json={"status": "Success"})
        if method == "GET":
            obj = self.objects.get(path)
            return (
                httpx.Response(200, json=obj)
                if obj
                else httpx.Response(404, json={"message": "not found"})
            )
        return httpx.Response(501, json={"message": f"unhandled {method} {path}"})
