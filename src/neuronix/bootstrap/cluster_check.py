"""``neuronix clusters validate --connect``: what a new cluster profile needs to work."""

from neuronix.clusters.domain import ClusterUnavailable
from neuronix.clusters.ports import ClusterAdapterFactory
from neuronix.clusters.profile import ClusterProfile
from neuronix.core.errors import PlatformError


async def check_profile(profile: ClusterProfile, factory: ClusterAdapterFactory) -> list[str]:
    """Lines starting ``OK``, ``WARN`` or ``FAIL`` (``FAIL`` means the profile is not usable)."""
    lines: list[str] = []
    try:
        adapter = factory.for_cluster(profile)
        health = await adapter.check_connectivity()
    except (ClusterUnavailable, PlatformError) as exc:
        return [f"FAIL {profile.name}: {exc.message}"]
    if not health.reachable:
        return [f"FAIL {profile.name}: {health.detail}"]
    lines.append(f"OK   {profile.name}: reachable ({health.version or health.detail})")
    try:
        inventory = await adapter.gpu_inventory()
    except ClusterUnavailable as exc:
        return [*lines, f"FAIL {profile.name}: cannot read GPU inventory: {exc.message}"]
    declared = {g.name: g for g in profile.spec.gpu_classes}
    for cls in inventory.classes:
        resource = declared[cls.name].resource_name
        if resource == "none":
            continue
        if cls.total == 0:
            lines.append(
                f"WARN {profile.name}: no node advertises {resource!r} for GPU class {cls.name!r} "
                "(check the device plugin and the class's nodeSelector)"
            )
        else:
            lines.append(
                f"OK   {profile.name}: GPU class {cls.name!r}: {cls.total} on {cls.nodes} node(s)"
            )
    return lines
