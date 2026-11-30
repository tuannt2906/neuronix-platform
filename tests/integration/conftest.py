"""Integration fixtures: real PostgreSQL and Redis through testcontainers (needs Docker)."""

import asyncio
import itertools
import os
from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer
from tests.s3_fixtures import s3_endpoint, s3_http_client, s3_store  # noqa: F401

from neuronix.database import migrate

POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:7-alpine"

_db_counter = itertools.count(1)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[str]:
    """URL (asyncpg driver) of the server's default database.

    Uses ``NEURONIX_TEST_POSTGRES_URL`` when set (an existing PostgreSQL >= 15 server on which the
    tests may create databases); otherwise starts a throwaway container (needs Docker).
    """
    external = os.environ.get("NEURONIX_TEST_POSTGRES_URL")
    if external:
        yield external
        return
    with PostgresContainer(POSTGRES_IMAGE, driver="asyncpg") as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    """Uses ``NEURONIX_TEST_REDIS_URL`` when set; otherwise a throwaway container."""
    external = os.environ.get("NEURONIX_TEST_REDIS_URL")
    if external:
        yield external
        return
    with RedisContainer(REDIS_IMAGE) as redis:
        host = redis.get_container_host_ip()
        port = redis.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"


async def _create_database(server_url: str) -> str:
    name = f"neuronix_test_{next(_db_counter)}"
    admin = create_async_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await admin.dispose()
    return make_url(server_url).set(database=name).render_as_string(hide_password=False)


@pytest.fixture
async def empty_database_url(postgres_server: str) -> str:
    """A brand-new database with NO schema (for migration tests)."""
    return await _create_database(postgres_server)


@pytest.fixture
async def database_url(postgres_server: str) -> str:
    """A brand-new database migrated to head."""
    url = await _create_database(postgres_server)
    await asyncio.to_thread(migrate.upgrade, url)  # Alembic runs its own event loop
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(database_url)
    try:
        yield eng
    finally:
        await eng.dispose()
