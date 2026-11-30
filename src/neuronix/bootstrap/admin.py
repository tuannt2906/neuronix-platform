"""One-time creation of the first project and platform-admin key (``neuronix bootstrap-admin``)."""

from neuronix.config.secrets import SecretProvider
from neuronix.config.settings import Settings
from neuronix.core.clock import SystemClock
from neuronix.database.engine import create_engine, create_session_factory
from neuronix.database.uow import SqlUnitOfWork
from neuronix.security.service import AuthService, BootstrapResult


async def bootstrap_admin(
    settings: Settings,
    provider: SecretProvider,
    *,
    project_slug: str,
    project_name: str,
    admin_name: str,
) -> BootstrapResult:
    dsn = (await provider.resolve(settings.database.dsn_ref)).get_secret_value()
    pepper = (await provider.resolve(settings.security.api_key_pepper_ref)).get_secret_value()
    engine = create_engine(dsn, settings.database)
    try:
        factory = create_session_factory(engine)
        auth = AuthService(
            uow_factory=lambda: SqlUnitOfWork(factory),
            pepper=pepper,
            env=settings.env,
            clock=SystemClock(),
        )
        return await auth.bootstrap_admin(
            project_slug=project_slug, project_name=project_name, admin_name=admin_name
        )
    finally:
        await engine.dispose()
