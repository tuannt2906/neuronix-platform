"""``neuronix`` command line: one image, many roles (ADR-0002)."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from pydantic import ValidationError

from neuronix import __version__
from neuronix.clusters.profile import ClusterProfileError, load_profile, profile_json_schema
from neuronix.config.secrets import EnvFileSecretProvider
from neuronix.config.settings import Settings, load_settings
from neuronix.core.errors import PlatformError
from neuronix.core.logging import configure_logging

app = typer.Typer(
    help="Neuronix: self-hosted AI model hosting and serving platform.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
db_app = typer.Typer(help="Database migrations.", no_args_is_help=True)
clusters_app = typer.Typer(help="Cluster profile tooling.", no_args_is_help=True)
config_app = typer.Typer(help="Inspect configuration.", no_args_is_help=True)
app.add_typer(db_app, name="db")
app.add_typer(clusters_app, name="clusters")
app.add_typer(config_app, name="config")


@contextmanager
def _friendly_errors() -> Iterator[None]:
    """Turn expected failures into a one-line message and a non-zero exit, not a traceback."""
    try:
        yield
    except PlatformError as exc:
        typer.echo(f"error [{exc.code}]: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except ValidationError as exc:
        typer.echo("error [configuration_error]: invalid settings", err=True)
        for e in exc.errors():
            typer.echo(f"  {'.'.join(str(p) for p in e['loc'])}: {e['msg']}", err=True)
        raise typer.Exit(2) from exc


def _settings_for(service: str) -> Settings:
    settings = load_settings()
    configure_logging(
        level=settings.observability.log_level,
        fmt=settings.observability.log_format,
        service=service,
    )
    return settings


def _dsn(settings: Settings) -> str:
    return asyncio.run(
        EnvFileSecretProvider().resolve(settings.database.dsn_ref)
    ).get_secret_value()


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def api() -> None:
    """Run the management API (/api/v1)."""
    from neuronix.bootstrap.container import build_api_app

    with _friendly_errors():
        settings = _settings_for("api")
        uvicorn.run(
            build_api_app(settings),
            host=settings.api.host,
            port=settings.api.port,
            log_config=None,
            access_log=False,  # AccessLogMiddleware logs requests with their request id
        )


@app.command()
def gateway() -> None:
    """Run the inference gateway (/v1)."""
    from neuronix.bootstrap.container import build_gateway_app

    with _friendly_errors():
        settings = _settings_for("gateway")
        uvicorn.run(
            build_gateway_app(settings),
            host=settings.gateway.host,
            port=settings.gateway.port,
            log_config=None,
            access_log=False,  # AccessLogMiddleware logs requests with their request id
        )


@app.command()
def worker() -> None:
    """Run the worker: job consumer plus leader-elected controller duties."""
    from neuronix.bootstrap.container import run_worker_process

    with _friendly_errors():
        settings = _settings_for("worker")
        asyncio.run(run_worker_process(settings))


@app.command("mock-runtime")
def mock_runtime() -> None:
    """Run the mock inference server (configured by MOCK_* environment variables)."""
    import os

    from neuronix.runtimes.mock.server import MockConfig, build_mock_app

    configure_logging(
        level="INFO",
        fmt="json"
        if os.environ.get("NEURONIX__OBSERVABILITY__LOG_FORMAT") == "json"
        else "console",
        service="mock-runtime",
    )
    config = MockConfig.from_env()
    uvicorn.run(
        build_mock_app(config),
        host="0.0.0.0",  # noqa: S104 - inside the container network
        port=int(os.environ.get("MOCK_PORT", "8000")),
        log_config=None,
        access_log=False,
    )


@app.command("model-fetch")
def model_fetch(
    uri: Annotated[str, typer.Argument(help="s3://bucket/prefix/ of the model version.")],
    dest: Annotated[Path, typer.Argument(help="Directory to download into.")],
    digest: Annotated[
        str, typer.Option(help="Artifact digest; skips the download if present.")
    ] = "",
) -> None:
    """Download a model version's artifacts (used as the engine's init container)."""
    from neuronix.registry.fetch import fetch_model

    with _friendly_errors():
        settings = load_settings()
        st = settings.storage
        provider = EnvFileSecretProvider()
        if not (st.endpoint_url and st.access_key_ref and st.secret_key_ref):
            raise typer.BadParameter("storage endpoint and credentials must be configured")
        access = asyncio.run(provider.resolve(st.access_key_ref)).get_secret_value()
        secret = asyncio.run(provider.resolve(st.secret_key_ref)).get_secret_value()
        count = fetch_model(
            uri,
            dest,
            endpoint_url=st.endpoint_url,
            access_key=access,
            secret_key=secret,
            region=st.region,
            digest=digest or None,
        )
    typer.echo(f"fetched {count} file(s) into {dest}" if count else "already up to date")


@app.command("bootstrap-admin")
def bootstrap_admin_command(
    project: Annotated[str, typer.Option(help="Project slug (created if missing).")] = "default",
    project_name: Annotated[str, typer.Option(help="Display name for a new project.")] = "Default",
    name: Annotated[str, typer.Option(help="Name of the platform-admin principal.")] = "admin",
) -> None:
    """Create the first project and a platform-admin API key. The key is printed once."""
    from neuronix.bootstrap.admin import bootstrap_admin

    with _friendly_errors():
        settings = load_settings()
        result = asyncio.run(
            bootstrap_admin(
                settings,
                EnvFileSecretProvider(),
                project_slug=project,
                project_name=project_name,
                admin_name=name,
            )
        )
    typer.echo(f"project:   {result.project.slug} ({result.project.id})")
    typer.echo(f"principal: {result.principal.name} ({result.principal.id}), role platform-admin")
    typer.echo("API key (shown once, store it now):")
    typer.echo(result.key.full_key)


@db_app.command("upgrade")
def db_upgrade(revision: Annotated[str, typer.Option(help="Target revision.")] = "head") -> None:
    """Apply migrations."""
    from neuronix.database import migrate

    with _friendly_errors():
        migrate.upgrade(_dsn(load_settings()), revision)


@db_app.command("downgrade")
def db_downgrade(revision: Annotated[str, typer.Option(help="Target revision.")] = "-1") -> None:
    """Revert migrations (default: one step)."""
    from neuronix.database import migrate

    with _friendly_errors():
        migrate.downgrade(_dsn(load_settings()), revision)


@db_app.command("current")
def db_current() -> None:
    """Show the current migration revision."""
    from neuronix.database import migrate

    with _friendly_errors():
        migrate.current(_dsn(load_settings()))


@clusters_app.command("validate")
def clusters_validate(
    files: Annotated[list[Path], typer.Argument(help="Cluster profile YAML files.")],
    connect: Annotated[
        bool,
        typer.Option(
            "--connect", help="Also reach the cluster: credentials, permissions, GPU inventory."
        ),
    ] = False,
) -> None:
    """Validate cluster profile files against the schema; with --connect, also check the cluster."""
    failed = False
    profiles = []
    for path in files:
        try:
            profile = load_profile(path)
        except ClusterProfileError as exc:
            failed = True
            typer.echo(f"FAIL {exc.message}", err=True)
        else:
            profiles.append(profile)
            typer.echo(f"OK   {path} ({profile.name}, adapter={profile.spec.adapter})")
    if connect and profiles:
        from neuronix.bootstrap.cluster_check import check_profile
        from neuronix.clusters.factory import DefaultClusterFactory

        async def run() -> list[str]:
            factory = DefaultClusterFactory(secrets=EnvFileSecretProvider())
            try:
                return [line for p in profiles for line in await check_profile(p, factory)]
            finally:
                await factory.aclose()

        for line in asyncio.run(run()):
            typer.echo(line, err=line.startswith("FAIL"))
            failed = failed or line.startswith("FAIL")
    if failed:
        raise typer.Exit(1)


@clusters_app.command("schema")
def clusters_schema(
    output: Annotated[
        Path | None, typer.Option(help="Write to this file instead of stdout.")
    ] = None,
    check: Annotated[bool, typer.Option(help="Fail if --output is out of date.")] = False,
) -> None:
    """Emit the ClusterProfile JSON Schema."""
    rendered = json.dumps(profile_json_schema(), indent=2, sort_keys=True) + "\n"
    if output is None:
        typer.echo(rendered, nl=False)
        return
    if check:
        if not output.is_file() or output.read_text(encoding="utf-8") != rendered:
            typer.echo(f"{output} is out of date; run `make schema`", err=True)
            raise typer.Exit(1)
        return
    output.write_text(rendered, encoding="utf-8")


@config_app.command("show")
def config_show() -> None:
    """Print effective settings. Safe to share: secrets are references, never values."""
    with _friendly_errors():
        typer.echo(load_settings().model_dump_json(indent=2))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
