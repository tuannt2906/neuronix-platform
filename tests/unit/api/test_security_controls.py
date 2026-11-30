"""Phase 5 security controls: audited denials, key quotas, expiry and rotation, the RBAC matrix."""

from collections.abc import AsyncIterator

import httpx
import pytest
from tests.fakes import memory_db
from tests.unit.world import World

from neuronix.api.app import create_app
from neuronix.config.settings import Settings
from neuronix.core.errors import (
    AuthenticationError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from neuronix.security.domain import Action, Binding, Principal, Role, is_allowed


@pytest.fixture
async def api(world: World) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings=Settings(), readiness_checks={}, services=world.api_services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as client:
        yield client


async def headers(world: World, role: str) -> dict[str, str]:
    created = await world.auth.create_api_key(
        world.admin, project_id=world.project_id, service_account=f"{role}-x", role=Role(role)
    )
    return {"Authorization": f"Bearer {created.full_key}"}


# ------------------------------------------------------------------ audited denials
async def test_a_denied_action_is_refused_with_403_and_audited(
    api: httpx.AsyncClient, world: World
) -> None:
    viewer = await headers(world, "viewer")
    r = await api.post("/api/v1/models", headers=viewer, json={"name": "x", "task": "chat"})
    assert r.status_code == 403
    assert r.json()["code"] == "permission_denied"

    [entry] = [a for a in world.db.audit if a.entry.action == "access.denied"]
    assert entry.entry.details == {"attempted": "model:write"}
    assert entry.entry.project_id == world.project_id
    assert entry.entry.actor_id  # who tried
    assert entry.entry.request_id == r.headers["x-request-id"]  # tie it to the request

    # the platform admin can read the trail
    admin = {"Authorization": f"Bearer {await _admin_key(world)}"}
    rows = (
        await api.get("/api/v1/audit-logs", headers=admin, params={"action": "access.denied"})
    ).json()
    assert len(rows) == 1


async def _admin_key(world: World) -> str:
    created = await world.auth.create_api_key(
        world.admin, project_id=world.project_id, name="admin-read"
    )
    return created.full_key


async def test_a_failing_audit_never_turns_a_403_into_a_500(
    api: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit store down")

    viewer = await headers(world, "viewer")  # created while auditing still works
    monkeypatch.setattr(memory_db._Audit, "add", broken)
    r = await api.post("/api/v1/models", headers=viewer, json={"name": "x", "task": "chat"})
    assert r.status_code == 403


async def test_cross_project_access_is_denied_and_audited_against_the_target_project(
    api: httpx.AsyncClient, world: World
) -> None:
    other = {
        "Authorization": "Bearer "
        + (
            await world.auth.create_api_key(
                world.admin,
                project_id=world.project_id,
                service_account="p-admin",
                role=Role.PROJECT_ADMIN,
            )
        ).full_key
    }
    await world.deployments.list(world.admin)  # sanity: wiring works
    r = await api.get("/api/v1/api-keys", headers=other, params={"project_id": "prj_elsewhere"})
    assert r.status_code == 403
    assert [a.entry.project_id for a in world.db.audit if a.entry.action == "access.denied"] == [
        "prj_elsewhere"
    ]


# -------------------------------------------------------------- quotas on keys
async def test_a_key_carries_validated_quotas_into_its_principal(world: World) -> None:
    created = await world.auth.create_api_key(
        world.admin,
        project_id=world.project_id,
        service_account="limited",
        quota={"rpm": 30, "tpm": 10_000, "concurrency": 2},
    )
    principal = await world.auth.authenticate(f"Bearer {created.full_key}")
    assert (principal.rate_limit_rpm, principal.tpm_limit, principal.concurrency_limit) == (
        30,
        10_000,
        2,
    )
    for bad in ({"rps": 1}, {"rpm": 0}, {"tpm": -5}):
        with pytest.raises(InvalidRequestError):
            await world.auth.create_api_key(world.admin, project_id=world.project_id, quota=bad)


async def test_quota_is_visible_on_the_key_through_the_api(
    api: httpx.AsyncClient, world: World
) -> None:
    admin = {"Authorization": f"Bearer {await _admin_key(world)}"}
    r = await api.post("/api/v1/api-keys", headers=admin, json={"name": "q", "quota": {"tpm": 500}})
    assert r.status_code == 201
    assert r.json()["quota"] == {"tpm": 500}
    bad = await api.post("/api/v1/api-keys", headers=admin, json={"quota": {"rpm": 0}})
    assert bad.status_code == 400


# ------------------------------------------------------------- expiry and rotation
async def test_expired_keys_stop_working(world: World) -> None:
    created = await world.auth.create_api_key(
        world.admin, project_id=world.project_id, expires_in_days=1
    )
    await world.auth.authenticate(f"Bearer {created.full_key}")
    world.clock.advance(25 * 3600)
    with pytest.raises(AuthenticationError):
        await world.auth.authenticate(f"Bearer {created.full_key}")


async def test_rotation_issues_a_replacement_and_retires_the_old_key_after_the_grace_period(
    world: World,
) -> None:
    old = await world.auth.create_api_key(
        world.admin,
        project_id=world.project_id,
        service_account="svc",
        role=Role.DEVELOPER,
        quota={"rpm": 5},
    )
    new = await world.auth.rotate_api_key(world.admin, old.record.id, grace_hours=2)
    assert new.full_key != old.full_key
    assert (new.record.principal_id, new.record.scopes) == (
        old.record.principal_id,
        old.record.scopes,
    )
    assert new.record.rate_limit_override == {"rpm": 5}

    for key in (old, new):  # both work during the grace period
        who = await world.auth.authenticate(f"Bearer {key.full_key}")
        assert who.id == old.record.principal_id
    world.clock.advance(3 * 3600)
    with pytest.raises(AuthenticationError):
        await world.auth.authenticate(f"Bearer {old.full_key}")
    await world.auth.authenticate(f"Bearer {new.full_key}")
    assert "api_key.rotate" in world.db.actions()


async def test_rotation_without_grace_revokes_immediately_and_is_guarded(world: World) -> None:
    old = await world.auth.create_api_key(world.admin, project_id=world.project_id)
    new = await world.auth.rotate_api_key(world.admin, old.record.id, grace_hours=0)
    with pytest.raises(AuthenticationError):
        await world.auth.authenticate(f"Bearer {old.full_key}")
    with pytest.raises(ConflictError):
        await world.auth.rotate_api_key(world.admin, old.record.id)  # already retired
    with pytest.raises(NotFoundError):
        await world.auth.rotate_api_key(world.admin, "key_missing")
    with pytest.raises(InvalidRequestError):
        await world.auth.rotate_api_key(world.admin, new.record.id, grace_hours=-1)
    with pytest.raises(PermissionDeniedError):
        await world.auth.rotate_api_key(world.viewer, new.record.id)


async def test_rotation_through_the_api(api: httpx.AsyncClient, world: World) -> None:
    admin = {"Authorization": f"Bearer {await _admin_key(world)}"}
    created = (await api.post("/api/v1/api-keys", headers=admin, json={"name": "k"})).json()
    r = await api.post(
        f"/api/v1/api-keys/{created['id']}/rotate", headers=admin, json={"grace_hours": 1}
    )
    assert r.status_code == 201
    assert r.json()["key"] != created["key"]
    old = (await api.get("/api/v1/api-keys", headers=admin)).json()
    expiry = next(k for k in old if k["id"] == created["id"])["expires_at"]
    assert expiry is not None  # the old key now has an end date
    again = await api.post(f"/api/v1/api-keys/{created['id']}/rotate", headers=admin)
    assert again.status_code == 201  # the old key is still active within its grace period


# ------------------------------------------------------------------- RBAC matrix
A = Action
# The documented matrix, written out independently of the implementation.
MATRIX: dict[Role, set[Action]] = {
    Role.VIEWER: {A.MODEL_READ, A.DEPLOYMENT_READ, A.CLUSTER_READ, A.USAGE_READ},
    Role.INFERENCE: {A.INFERENCE_INVOKE, A.MODEL_READ},
    Role.DEVELOPER: {
        A.MODEL_READ,
        A.DEPLOYMENT_READ,
        A.CLUSTER_READ,
        A.USAGE_READ,
        A.MODEL_WRITE,
        A.DEPLOYMENT_WRITE,
        A.INFERENCE_INVOKE,
    },
    Role.PROJECT_ADMIN: {
        A.MODEL_READ,
        A.DEPLOYMENT_READ,
        A.CLUSTER_READ,
        A.USAGE_READ,
        A.MODEL_WRITE,
        A.DEPLOYMENT_WRITE,
        A.INFERENCE_INVOKE,
        A.MODEL_DELETE,
        A.KEY_MANAGE,
        A.APPROVAL_WRITE,
    },
    Role.PLATFORM_ADMIN: set(Action),
}


def principal(
    role: Role, *, project: str = "prj_1", scopes: frozenset[str] | None = None
) -> Principal:
    kwargs = {"scopes": scopes} if scopes is not None else {}
    return Principal(
        id="prn_x",
        name="x",
        kind="service",
        project_id=project,
        bindings=frozenset({Binding(None if role is Role.PLATFORM_ADMIN else project, role)}),
        **kwargs,
    )


@pytest.mark.parametrize("action", list(Action))
@pytest.mark.parametrize("role", list(Role))
def test_rbac_matrix_inside_the_project(role: Role, action: Action) -> None:
    assert is_allowed(principal(role), action, "prj_1") == (action in MATRIX[role]), (role, action)


@pytest.mark.parametrize("action", list(Action))
@pytest.mark.parametrize("role", [r for r in Role if r is not Role.PLATFORM_ADMIN])
def test_a_project_role_never_reaches_another_project_or_platform_resources(
    role: Role, action: Action
) -> None:
    assert not is_allowed(principal(role), action, "prj_other")
    assert not is_allowed(principal(role), action, None)  # platform-level: audit log, projects


def test_only_the_platform_admin_reads_the_audit_log() -> None:
    for role in Role:
        assert is_allowed(principal(role), Action.AUDIT_READ, None) == (role is Role.PLATFORM_ADMIN)


@pytest.mark.parametrize("action", list(Action))
def test_key_scopes_narrow_what_a_role_may_do(action: Action) -> None:
    inference_only = principal(Role.PROJECT_ADMIN, scopes=frozenset({"inference"}))
    management_only = principal(Role.PROJECT_ADMIN, scopes=frozenset({"management"}))
    in_project_admin = action in MATRIX[Role.PROJECT_ADMIN]
    if action is Action.INFERENCE_INVOKE:
        assert is_allowed(inference_only, action, "prj_1")
        assert not is_allowed(management_only, action, "prj_1")
    else:
        assert not is_allowed(inference_only, action, "prj_1")
        assert is_allowed(management_only, action, "prj_1") == in_project_admin


async def test_privilege_escalation_attempts_are_audited_as_denials(
    api: httpx.AsyncClient, world: World
) -> None:
    # a developer-level key may not mint a project-admin key
    dev = {"Authorization": f"Bearer {(await _developer_key(world)).full_key}"}
    r = await api.post(
        "/api/v1/api-keys",
        headers=dev,
        json={"service_account": "sneaky", "role": "project-admin"},
    )
    assert r.status_code == 403
    attempts = [
        a.entry.details["attempted"] for a in world.db.audit if a.entry.action == "access.denied"
    ]
    assert attempts  # the escalation attempt is on the record
    assert any(a.startswith("grant-role") or a == "key:manage" for a in attempts)


async def _developer_key(world: World):  # type: ignore[no-untyped-def]
    # the developer role cannot manage keys at all, so this exercises the first check; a
    # project-admin trying to grant platform rights is covered by the role-escalation rule
    return await world.auth.create_api_key(
        world.admin, project_id=world.project_id, service_account="dev-svc", role=Role.DEVELOPER
    )
