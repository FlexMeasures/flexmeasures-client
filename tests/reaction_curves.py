"""Reaction curves for tests: the curve FlexMeasures serves for a device's plan, band and the deviations it lets pass."""

from __future__ import annotations

import math
from collections.abc import Sequence

from flexmeasures_client.reaction import GroupLimit, ReactionRule


def served_curve(
    p: float,
    band: Sequence[Sequence[float]] | None = None,
    react: float = 1.0,
    passes: Sequence[float | None] | None = None,
) -> list[list[float]]:
    """The curve of a device planned at ``p`` that absorbs a deviation one to one within its band, as ``[deviation, setpoint]`` points.

    Its setpoint is ``p - deviation``; across a hole, it is held at the edge of the mode it is in until the line reaches the next mode,
    which the curve draws as a jump (a repeated deviation), and beyond the band's outer edges it is flat.
    A device that does not react (``react`` 0), or whose band is its plan alone, gets a flat curve at its plan.
    ``passes`` are the deviations it lets pass, below and above zero, as ``(low, high)`` with ``low <= 0 <= high``:
    the curve is flat at the plan between them, and ``None`` makes it flat at the plan all the way on that side.

    :param p:      The plan value.
    :param band:   The ranges the device may run in, as ``[low, high]`` pairs; by default the plan alone.
    :param react:  0 for a device that follows its plan, 1 for one that absorbs.
    :param passes: The deviations the device lets pass; by default none.
    """
    ranges = sorted((float(low), float(high)) for low, high in (band or [[p, p]]))
    if react == 0 or all(low == high == p for low, high in ranges):
        return [[0.0, float(p)]]
    current = next(r for r in ranges if r[0] - 1e-9 <= p <= r[1] + 1e-9)
    points: list[tuple[float, float]] = [(0.0, float(p))]
    # Towards higher setpoints (negative deviations): the modes above, nearest first.
    up = [current] + [r for r in ranges if r[0] > current[1]]
    for i, (low, high) in enumerate(up):
        if i:
            points += [(p - low, up[i - 1][1]), (p - low, low)]
        points.append((p - high, high))
    # Towards lower setpoints (positive deviations): the modes below, nearest first.
    down = [current] + sorted((r for r in ranges if r[1] < current[0]), reverse=True)
    for i, (low, high) in enumerate(down):
        if i:
            points += [(p - high, down[i - 1][0]), (p - high, high)]
        points.append((p - low, low))
    low_pass, high_pass = passes if passes is not None else (0.0, 0.0)
    shifted: list[tuple[float, float]] = []
    for d, s in points:
        if d < 0:
            if low_pass is None or math.isinf(low_pass):
                continue
            shifted.append((d + low_pass, s))
        elif d > 0:
            if high_pass is None or math.isinf(high_pass):
                continue
            shifted.append((d + high_pass, s))
        else:
            shifted += [
                (
                    (
                        low_pass
                        if low_pass is not None and not math.isinf(low_pass)
                        else 0.0
                    ),
                    float(p),
                ),
                (
                    (
                        high_pass
                        if high_pass is not None and not math.isinf(high_pass)
                        else 0.0
                    ),
                    float(p),
                ),
            ]
    # Ascending deviations; at a jump, the setpoint nearer the plan's side comes first on the way out from zero.
    shifted.sort(key=lambda point: (point[0], -point[1]))
    curve: list[list[float]] = []
    for d, s in shifted:
        point = [d + 0.0, s + 0.0]
        if not curve or curve[-1] != point:
            curve.append(point)
    return curve


def rule(
    p: float,
    *band: Sequence[float],
    reference: float = 4.0,
    react: float = 1.0,
    passes: Sequence[float | None] | None = None,
    groups: Sequence[GroupLimit] = (),
) -> ReactionRule:
    """A reaction rule for a device planned at ``p``, with the curve :func:`served_curve` gives for its band."""
    return ReactionRule(
        reference=reference,
        curve=[tuple(point) for point in served_curve(p, list(band) or None, react, passes)],  # type: ignore[misc]
        groups=groups,
    )
