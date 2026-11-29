"""Async engine and session factory."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from neuronix.config.settings import DatabaseSettings


def create_engine(dsn: str, settings: DatabaseSettings) -> AsyncEngine:
    return create_async_engine(
        dsn,
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        echo=settings.echo,
        pool_pre_ping=True,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def ping(engine: AsyncEngine) -> None:
    """Raise if the database is unreachable (used by readiness checks)."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
