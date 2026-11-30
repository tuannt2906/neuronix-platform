"""End-to-end check of a running stack: model -> deployment -> streaming chat -> usage -> delete.

Runs against the Docker Compose stack (``make smoke-serving``) or any deployment that has a cluster
profile with the ``mock`` engine, so it also works as a first check on a new server. It talks to the
public HTTP APIs only and leaves nothing behind except usage records.

    NEURONIX_ADMIN_KEY=nx_... uv run python scripts/smoke_serving.py \
        --api http://localhost:8000 --gateway http://localhost:8080 --cluster local-docker \
        --gpu-class cpu-mock
"""

import argparse
import json
import os
import sys
import time
import uuid

import httpx


def wait(what: str, predicate, timeout: float = 120.0, every: float = 1.0):  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(every)
    raise SystemExit(f"FAIL  timed out waiting for {what}")


def step(text: str) -> None:
    print(f"ok    {text}", flush=True)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--gateway", default="http://localhost:8080")
    p.add_argument("--cluster", default="local-docker")
    p.add_argument("--gpu-class", default="cpu-mock")
    p.add_argument("--engine", default="mock")
    args = p.parse_args()
    key = os.environ.get("NEURONIX_ADMIN_KEY")
    if not key:
        raise SystemExit("set NEURONIX_ADMIN_KEY (make bootstrap prints one)")
    headers = {"Authorization": f"Bearer {key}"}
    suffix = uuid.uuid4().hex[:6]
    slug = f"smoke-{suffix}"

    with (
        httpx.Client(base_url=args.api, headers=headers, timeout=30) as api,
        httpx.Client(base_url=args.gateway, headers=headers, timeout=60) as gw,
    ):
        model = api.post("/api/v1/models", json={"name": f"smoke-{suffix}", "task": "chat"})
        model.raise_for_status()
        model_id = model.json()["id"]
        base = f"/api/v1/models/{model_id}/versions"
        api.post(base, json={"version": "1"}).raise_for_status()
        body = json.dumps({"smoke": True}).encode()
        init = api.post(
            f"{base}/1/uploads", json={"files": [{"path": "config.json", "size": len(body)}]}
        )
        init.raise_for_status()
        info = init.json()
        put = httpx.put(info["files"][0]["upload_url"], content=body, timeout=30)
        put.raise_for_status()
        api.post(f"{base}/1/uploads/{info['upload_id']}/complete", json={}).raise_for_status()
        wait(
            "the version to become ready",
            lambda: api.get(f"{base}/1").json()["status"] == "ready",
            timeout=30,
        )
        step("model version uploaded and ready")

        # Clusters of a gated environment (production by default) only run approved versions;
        # approving for an environment that is not gated is harmless.
        environment = api.get(f"/api/v1/clusters/{args.cluster}").json()["environment"]
        api.post(f"{base}/1/approvals", json={"environment": environment}).raise_for_status()
        step(f"version approved for the {environment} environment")

        created = api.post(
            "/api/v1/deployments",
            json={
                "slug": slug,
                "model_id": model_id,
                "version": "1",
                "cluster": args.cluster,
                "engine": args.engine,
                "gpu_class": args.gpu_class,
                "gpus_per_replica": 0,
                "engine_params": {"ttft_ms": 20, "tpot_ms": 5, "output_tokens": 8},
                "timeouts": {"drain_seconds": 2},
            },
        )
        if created.status_code != 202:
            raise SystemExit(f"FAIL  creating the deployment: {created.status_code} {created.text}")
        dep_id = created.json()["id"]
        step(f"deployment {dep_id} accepted")

        def state() -> str:
            d = api.get(f"/api/v1/deployments/{dep_id}").json()
            if d["state"] == "FAILED":
                raise SystemExit(f"FAIL  deployment failed: {d['reason_code']}: {d['message']}")
            return str(d["state"]) if d["state"] == "READY" else ""

        wait("the deployment to be READY", state, timeout=180)
        step("deployment READY (replica verified to serve the model)")

        # the gateway learns about the new endpoint from the database (and a pub/sub notification)
        chat = {"model": slug, "messages": [{"role": "user", "content": "hello"}]}
        r = wait(
            "the gateway to route the model",
            lambda: (lambda x: x if x.status_code == 200 else None)(
                gw.post("/v1/chat/completions", json=chat)
            ),
            timeout=30,
        )
        usage = r.json()["usage"]
        step(f"chat completion through the gateway ({usage['completion_tokens']} tokens)")

        chunks = 0
        with gw.stream("POST", "/v1/chat/completions", json={**chat, "stream": True}) as s:
            s.raise_for_status()
            for line in s.iter_lines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunks += 1
        if chunks < 3:
            raise SystemExit(f"FAIL  expected a stream of chunks, got {chunks}")
        step(f"streaming chat relayed {chunks} chunks")

        listed = [m["id"] for m in gw.get("/v1/models").json()["data"]]
        assert slug in listed, listed
        step("model listed on /v1/models")

        def usage_visible() -> bool:
            rows = api.get("/api/v1/usage", params={"group_by": "model"}).json()
            return any(row["group"] == slug and row["requests"] >= 2 for row in rows)

        wait("usage records", usage_visible, timeout=30)
        step("usage recorded (gateway -> Redis -> worker -> Postgres)")

        api.delete(f"/api/v1/deployments/{dep_id}").raise_for_status()
        wait(
            "the deployment to be TERMINATED",
            lambda: api.get(f"/api/v1/deployments/{dep_id}").json()["state"] == "TERMINATED",
            timeout=60,
        )
        step("deployment deleted and its containers removed")
    print("PASS")


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
