import asyncio

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from neuronix.database import migrate
from neuronix.database.orm import Base

EXPECTED_TABLES = {
    "projects",
    "principals",
    "role_bindings",
    "api_keys",
    "audit_logs",
    "jobs",
    "models",
    "model_versions",
    "model_uploads",
    "version_approvals",
    "clusters",
    "deployments",
    "deployment_events",
    "deployment_endpoints",
    "model_aliases",
    "alias_targets",
    "usage_records",
}


async def tables(url: str) -> set[str]:
    eng = create_async_engine(url)
    try:
        async with eng.connect() as conn:
            rows = await conn.execute(
                text("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
            )
            return {r[0] for r in rows} - {"alembic_version"}
    finally:
        await eng.dispose()


async def test_upgrade_downgrade_upgrade_cycle(empty_database_url: str) -> None:
    assert await tables(empty_database_url) == set()

    await asyncio.to_thread(migrate.upgrade, empty_database_url)
    assert await tables(empty_database_url) == EXPECTED_TABLES

    await asyncio.to_thread(migrate.downgrade, empty_database_url, "base")
    assert await tables(empty_database_url) == set()

    await asyncio.to_thread(migrate.upgrade, empty_database_url)  # re-apply cleanly
    assert await tables(empty_database_url) == EXPECTED_TABLES


async def test_upgrade_is_idempotent(database_url: str) -> None:
    await asyncio.to_thread(migrate.upgrade, database_url)  # already at head: no-op, no error
    assert await tables(database_url) == EXPECTED_TABLES


async def test_migration_matches_orm_models(engine: AsyncEngine) -> None:
    """The hand-written migration and the ORM mappings must not drift apart."""

    def diff(sync_conn) -> list:  # type: ignore[no-untyped-def,type-arg]
        ctx = MigrationContext.configure(
            sync_conn, opts={"compare_type": True, "compare_server_default": False}
        )
        return compare_metadata(ctx, Base.metadata)

    async with engine.connect() as conn:
        assert await conn.run_sync(diff) == []


async def test_database_constraints(engine: AsyncEngine) -> None:
    async def run(sql: str) -> None:
        async with engine.begin() as conn:
            await conn.execute(text(sql))

    await run("INSERT INTO projects (id, slug, name) VALUES ('prj_1', 'p1', 'P1')")
    await run("INSERT INTO principals (id, kind, name) VALUES ('prn_1', 'user', 'alice')")

    with pytest.raises(IntegrityError):  # slug unique
        await run("INSERT INTO projects (id, slug, name) VALUES ('prj_2', 'p1', 'dup')")
    with pytest.raises(IntegrityError):  # kind check
        await run("INSERT INTO principals (id, kind, name) VALUES ('prn_2', 'robot', 'r')")
    with pytest.raises(IntegrityError):  # role check
        await run("INSERT INTO role_bindings (principal_id, role) VALUES ('prn_1', 'wizard')")

    # NULLS NOT DISTINCT: a second platform-wide binding for the same role must be rejected.
    await run(
        "INSERT INTO role_bindings (principal_id, project_id, role) VALUES ('prn_1', NULL, 'viewer')"
    )
    with pytest.raises(IntegrityError):
        await run(
            "INSERT INTO role_bindings (principal_id, project_id, role) VALUES ('prn_1', NULL, 'viewer')"
        )
    # ...while the same role in a project is a different binding.
    await run(
        "INSERT INTO role_bindings (principal_id, project_id, role) VALUES ('prn_1', 'prj_1', 'viewer')"
    )

    with pytest.raises(IntegrityError):  # job status check
        await run("INSERT INTO jobs (kind, status) VALUES ('x', 'bogus')")

    await run(
        "INSERT INTO api_keys (id, prefix, key_hmac, principal_id, project_id) "
        "VALUES ('key_1', 'abc123', '\\x00', 'prn_1', 'prj_1')"
    )
    await run("DELETE FROM projects WHERE id = 'prj_1'")  # cascades to bindings and keys
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM api_keys"))).scalar_one() == 0
        remaining = (await conn.execute(text("SELECT count(*) FROM role_bindings"))).scalar_one()
        assert remaining == 1  # only the platform-wide one
