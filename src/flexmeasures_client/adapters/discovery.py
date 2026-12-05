"""Find the adapters that installed packages register, under the ``flexmeasures_client.adapters`` entry-point group.

A package registers its adapter class in its own ``pyproject.toml``, for example::

    [project.entry-points."flexmeasures_client.adapters"]
    mydevices = "mydevices_adapter:MyDevicesAdapter"

Nothing in the client lists adapters by hand.
"""

from __future__ import annotations

from importlib.metadata import EntryPoint, entry_points

ENTRY_POINT_GROUP = "flexmeasures_client.adapters"
"""The entry-point group adapters register themselves under."""

__all__ = ["ENTRY_POINT_GROUP", "AdapterNotFoundError", "available", "load"]


class AdapterNotFoundError(LookupError):
    """No installed package registers an adapter by the name asked for, or more than one does."""


def _registered() -> dict[str, list[EntryPoint]]:
    found: dict[str, list[EntryPoint]] = {}
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        found.setdefault(entry_point.name, []).append(entry_point)
    return found


def available() -> dict[str, EntryPoint]:
    """Return the registered adapters by name, without importing them.

    A name that more than one package registers is left out, as :func:`load` would refuse it.
    """
    return {
        name: points[0] for name, points in _registered().items() if len(points) == 1
    }


def load(name: str) -> type:
    """Import and return the adapter class registered under ``name``.

    :param name:                  The entry-point name, such as ``"s2"``.
    :raises AdapterNotFoundError: When no installed package registers that name, or more than one does.
    """
    points = _registered().get(name, [])
    if not points:
        known = ", ".join(sorted(_registered())) or "none"
        raise AdapterNotFoundError(
            f"No adapter named {name!r} is installed; installed adapters: {known}."
        )
    if len(points) > 1:
        targets = ", ".join(sorted(point.value for point in points))
        raise AdapterNotFoundError(
            f"More than one installed package registers an adapter named {name!r}: {targets}."
        )
    return points[0].load()
