from neuronix.registry.domain import RegistrationInfo


class NullRegistryBackend:
    """Registry mirror disabled (the default): nothing to do."""

    name = "none"

    async def on_version_registered(self, info: RegistrationInfo) -> dict[str, str] | None:
        return None
