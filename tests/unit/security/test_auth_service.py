from datetime import timedelta

import pytest
from tests.fakes.memory_db import MemoryDb

from neuronix.core.clock import FrozenClock
from neuronix.core.errors import (
    AuthenticationError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from neuronix.security.domain import Binding, Principal, Role
from neuronix.security.service import AuthService, BootstrapResult

PEPPER = "pepper-for-tests-0123456789"


@pytest.fixture
def db() -> MemoryDb:
    return MemoryDb()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture
def auth(db: MemoryDb, clock: FrozenClock) -> AuthService:
    return AuthService(uow_factory=db.uow, pepper=PEPPER, env="test", clock=clock)


async def bootstrap(auth: AuthService) -> tuple[BootstrapResult, Principal]:
    result = await auth.bootstrap_admin(project_slug="acme", project_name="Acme", admin_name="root")
    principal = await auth.authenticate(f"Bearer {result.key.full_key}")
    return result, principal


def test_pepper_must_be_long_enough(db: MemoryDb, clock: FrozenClock) -> None:
    with pytest.raises(InvalidRequestError):
        AuthService(uow_factory=db.uow, pepper="short", env="test", clock=clock)


async def test_bootstrap_creates_admin_who_can_authenticate(
    auth: AuthService, db: MemoryDb
) -> None:
    result, principal = await bootstrap(auth)
    assert result.key.full_key.startswith("nx_test_")
    assert principal.is_platform_admin
    assert principal.project_id == result.project.id
    assert principal.kind == "user"
    assert "bootstrap.admin" in db.actions()
    # the secret itself is never stored
    assert all(result.key.full_key not in repr(v) for v in db.keys.values())


async def test_bootstrap_reuses_an_existing_project(auth: AuthService, db: MemoryDb) -> None:
    first, _ = await bootstrap(auth)
    second = await auth.bootstrap_admin(project_slug="acme", project_name="x", admin_name="other")
    assert second.project.id == first.project.id
    assert len(db.projects) == 1


@pytest.mark.parametrize("header", [None, "Bearer nope", "Basic abc"])
async def test_invalid_credentials_are_rejected_uniformly(
    auth: AuthService, header: str | None
) -> None:
    await bootstrap(auth)
    with pytest.raises(AuthenticationError) as info:
        await auth.authenticate(header)
    assert info.value.http_status == 401


async def test_a_well_formed_but_unknown_key_is_rejected(auth: AuthService) -> None:
    await bootstrap(auth)
    other = AuthService(uow_factory=MemoryDb().uow, pepper=PEPPER, env="test", clock=FrozenClock())
    result = await other.bootstrap_admin(project_slug="x", project_name="x", admin_name="x")
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {result.key.full_key}")


async def test_wrong_pepper_invalidates_every_key(db: MemoryDb, clock: FrozenClock) -> None:
    a = AuthService(uow_factory=db.uow, pepper=PEPPER, env="test", clock=clock)
    result = await a.bootstrap_admin(project_slug="p", project_name="p", admin_name="n")
    rotated = AuthService(
        uow_factory=db.uow, pepper="another-pepper-0123456789", env="test", clock=clock
    )
    with pytest.raises(AuthenticationError):
        await rotated.authenticate(f"Bearer {result.key.full_key}")


async def test_revoked_and_expired_keys_stop_working(auth: AuthService, clock: FrozenClock) -> None:
    result, admin = await bootstrap(auth)
    temp = await auth.create_api_key(admin, project_id=result.project.id, expires_in_days=1)
    permanent = await auth.create_api_key(admin, project_id=result.project.id)
    await auth.authenticate(f"Bearer {temp.full_key}")

    clock.advance(timedelta(days=2).total_seconds())
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {temp.full_key}")

    await auth.revoke_api_key(admin, permanent.record.id)
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {permanent.full_key}")


async def test_disabled_principal_cannot_authenticate(auth: AuthService, db: MemoryDb) -> None:
    result, _ = await bootstrap(auth)
    from dataclasses import replace

    db.principals[result.principal.id] = replace(result.principal, disabled=True)
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {result.key.full_key}")


async def test_last_used_is_updated_at_most_once_per_interval(
    auth: AuthService, db: MemoryDb, clock: FrozenClock
) -> None:
    result, _ = await bootstrap(auth)
    key_id = result.key.record.id
    first = db.keys[key_id].last_used_at
    assert first == clock.now()
    clock.advance(10)
    await auth.authenticate(f"Bearer {result.key.full_key}")
    assert db.keys[key_id].last_used_at == first  # inside the 60 s window: no write
    clock.advance(60)
    await auth.authenticate(f"Bearer {result.key.full_key}")
    assert db.keys[key_id].last_used_at == clock.now()


async def test_service_account_gets_only_the_requested_role(auth: AuthService) -> None:
    result, admin = await bootstrap(auth)
    created = await auth.create_api_key(
        admin,
        project_id=result.project.id,
        service_account="batch-app",
        role=Role.INFERENCE,
        scopes=frozenset({"inference"}),
    )
    svc = await auth.authenticate(f"Bearer {created.full_key}")
    assert svc.kind == "service"
    assert svc.bindings == frozenset({Binding(result.project.id, Role.INFERENCE)})
    assert svc.scopes == frozenset({"inference"})
    assert not svc.is_platform_admin


async def test_delegation_never_escalates(auth: AuthService) -> None:
    result, admin = await bootstrap(auth)
    dev = await auth.create_api_key(
        admin, project_id=result.project.id, service_account="dev", role=Role.DEVELOPER
    )
    dev_principal = await auth.authenticate(f"Bearer {dev.full_key}")
    # developers cannot manage keys at all
    with pytest.raises(PermissionDeniedError):
        await auth.create_api_key(dev_principal, project_id=result.project.id)

    padmin = await auth.create_api_key(
        admin, project_id=result.project.id, service_account="pa", role=Role.PROJECT_ADMIN
    )
    pa = await auth.authenticate(f"Bearer {padmin.full_key}")
    await auth.create_api_key(
        pa, project_id=result.project.id, service_account="ok", role=Role.DEVELOPER
    )
    with pytest.raises(InvalidRequestError):  # platform-admin is never grantable through a key
        await auth.create_api_key(
            admin, project_id=result.project.id, service_account="x", role=Role.PLATFORM_ADMIN
        )


async def test_key_management_is_project_scoped(auth: AuthService, db: MemoryDb) -> None:
    result, admin = await bootstrap(auth)
    other = await auth.bootstrap_admin(project_slug="other", project_name="o", admin_name="o2")
    pa = await auth.create_api_key(
        admin, project_id=result.project.id, service_account="pa", role=Role.PROJECT_ADMIN
    )
    principal = await auth.authenticate(f"Bearer {pa.full_key}")
    with pytest.raises(PermissionDeniedError):
        await auth.list_api_keys(principal, other.project.id)
    other_key = next(k for k in db.keys.values() if k.project_id == other.project.id)
    with pytest.raises(PermissionDeniedError):
        await auth.revoke_api_key(principal, other_key.id)
    with pytest.raises(NotFoundError):
        await auth.revoke_api_key(principal, "key_missing")


@pytest.mark.parametrize("scopes", [frozenset(), frozenset({"bogus"})])
async def test_invalid_scopes_rejected(auth: AuthService, scopes: frozenset[str]) -> None:
    result, admin = await bootstrap(auth)
    with pytest.raises(InvalidRequestError):
        await auth.create_api_key(admin, project_id=result.project.id, scopes=scopes)


async def test_audit_log_is_platform_admin_only_and_records_key_events(
    auth: AuthService, db: MemoryDb
) -> None:
    result, admin = await bootstrap(auth)
    created = await auth.create_api_key(admin, project_id=result.project.id, name="ci")
    await auth.revoke_api_key(admin, created.record.id)
    entries = await auth.list_audit(admin, action="api_key.revoke")
    assert [e.entry.resource_id for e in entries] == [created.record.id]
    assert {"api_key.create", "api_key.revoke"} <= set(db.actions())
    assert created.full_key not in repr(db.audit)  # secrets never reach the audit log

    pa = await auth.create_api_key(
        admin, project_id=result.project.id, service_account="pa", role=Role.PROJECT_ADMIN
    )
    principal = await auth.authenticate(f"Bearer {pa.full_key}")
    with pytest.raises(PermissionDeniedError):
        await auth.list_audit(principal)
    assert Binding(result.project.id, Role.PROJECT_ADMIN) in principal.bindings
