"""Two reaction curves from the scheduling guide, drawn: a battery near a site limit, and a charger with a dead zone.

A reaction rule's curve gives a device's setpoint per deviation of the uncontrolled power from what the plan assumed.
The battery's curve is flat where moving would gain nothing, and absorbs one to one where the site would cross the price kink or its import limit.
The charger's curve jumps across its dead zone, between idle and its lowest charging power, rather than running through it.

Run it with ``python examples/reaction_rules_curves.py --out <dir>`` to write ``reaction-rules-curves.png``.
Plotting needs matplotlib (``uv sync --group examples``).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from flexmeasures_client.reaction import ReactionRule

#: The battery of the guide's single-device example: planned to discharge 1.137 kW of its 5 kW,
#: on a site importing 11.363 kW, with the price kink at 0 kW and a breach-priced import limit at 12 kW.
BATTERY_PLAN_KW = -1.137
BATTERY = ReactionRule(
    reference=12.5,
    curve=[(-17.5, 5.0), (-11.363, -1.137), (0.637, -1.137), (4.5, -5.0)],
)
BATTERY_SPAN = (-20.0, 7.0)

#: The charger of the guide's operation-modes example: planned at 4.4 kW, idle or charging 1.4 to 7.4 kW.
CHARGER_PLAN_KW = 4.4
CHARGER = ReactionRule(
    reference=-4.4, curve=[(-3.0, 7.4), (3.0, 1.4), (3.7, 1.4), (3.7, 0.0)]
)
CHARGER_SPAN = (-6.0, 6.0)

REACTION = "#2a78d6"
NEUTRAL = "#52514e"
WASH = "#eda100"
GRID = "#e4e3df"
SURFACE = "#fcfcfb"


def segments(
    rule: ReactionRule, span: tuple[float, float]
) -> tuple[list[list[tuple[float, float]]], list[tuple[float, float, float]]]:
    """The curve as runs of connected points over the span, flat beyond its ends, and its jumps as (deviation, from, to)."""
    points = [(span[0], rule.curve[0][1]), *rule.curve, (span[1], rule.curve[-1][1])]
    runs: list[list[tuple[float, float]]] = [[points[0]]]
    jumps = []
    for (d0, s0), (d1, s1) in zip(points, points[1:]):
        if d1 == d0:
            if s1 != s0:
                jumps.append((d0, s0, s1))
                runs.append([(d1, s1)])
            continue
        runs[-1].append((d1, s1))
    return runs, jumps


def plot(path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (left, right) = plt.subplots(1, 2, figsize=(10, 4.2), facecolor=SURFACE)
    for ax in (left, right):
        ax.set_facecolor(SURFACE)
        ax.grid(color=GRID, linewidth=1)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(GRID)
        ax.tick_params(colors=NEUTRAL, labelsize=9)
        ax.set_xlabel(
            "deviation of the uncontrolled power from the reference [kW]",
            color=NEUTRAL,
            fontsize=9,
        )
        ax.set_ylabel("setpoint [kW]", color=NEUTRAL, fontsize=9)

    def draw(ax, rule, span, plan):
        runs, jumps = segments(rule, span)
        for run in runs:
            xs, ys = zip(*run)
            ax.plot(
                xs, ys, color=REACTION, linewidth=2, solid_capstyle="round", zorder=3
            )
        for d, s0, s1 in jumps:
            ax.plot(
                [d, d], [s0, s1], color=REACTION, linewidth=1.5, alpha=0.6, zorder=2
            )
        ax.plot(
            [0],
            [plan],
            "o",
            color=REACTION,
            markersize=8,
            markeredgecolor=SURFACE,
            markeredgewidth=2,
            zorder=4,
        )
        ax.set_xlim(*span)

    # The battery: flat between the price kink and the import limit, absorbing beyond them.
    draw(left, BATTERY, BATTERY_SPAN, BATTERY_PLAN_KW)
    left.axvspan(-11.363, 0.637, color=WASH, alpha=0.12, linewidth=0, zorder=1)
    left.set_title(
        "A battery near a site limit", loc="left", color=NEUTRAL, fontsize=11
    )
    left.annotate(
        "plan: as forecast,\nno deviation",
        (0, BATTERY_PLAN_KW),
        (-7.5, 1.6),
        color=NEUTRAL,
        fontsize=8.5,
        arrowprops=dict(arrowstyle="-", color=NEUTRAL, linewidth=0.8),
    )
    left.text(
        -5.4,
        -3.0,
        "flat: between the kink and the limit,\nevery kWh costs the same",
        color=NEUTRAL,
        fontsize=8.5,
        ha="center",
    )
    left.text(
        -16.8,
        -3.6,
        "charges: the site\nwould export\nat the kink",
        color=NEUTRAL,
        fontsize=8.5,
        ha="center",
    )
    left.text(
        4.4,
        1.2,
        "discharges:\nthe site would\npass 12 kW",
        color=NEUTRAL,
        fontsize=8.5,
        ha="center",
    )
    left.set_ylim(-5.8, 5.8)

    # The charger: down to its lowest charging power, then a jump to idle across its dead zone.
    draw(right, CHARGER, CHARGER_SPAN, CHARGER_PLAN_KW)
    right.axhspan(0.0, 1.4, color=WASH, alpha=0.12, linewidth=0, zorder=1)
    right.set_title(
        "A charger with a dead zone", loc="left", color=NEUTRAL, fontsize=11
    )
    right.annotate(
        "plan: 4.4 kW",
        (0, CHARGER_PLAN_KW),
        (0.6, 6.2),
        color=NEUTRAL,
        fontsize=8.5,
        arrowprops=dict(arrowstyle="-", color=NEUTRAL, linewidth=0.8),
    )
    right.text(
        -5.7,
        0.55,
        "dead zone: no power between 0 and 1.4 kW",
        color=NEUTRAL,
        fontsize=8.5,
    )
    right.annotate(
        "jump to idle at 3.7 kW:\nthe curve never runs\nthrough the dead zone",
        (3.7, 0.7),
        (3.0, 3.0),
        color=NEUTRAL,
        fontsize=8.5,
        ha="center",
        arrowprops=dict(arrowstyle="-", color=NEUTRAL, linewidth=0.8),
    )
    right.set_ylim(-0.6, 8.2)

    fig.suptitle(
        "Reaction curves: a device's setpoint per deviation, drawn by FlexMeasures with each schedule",
        x=0.01,
        ha="left",
        color=NEUTRAL,
        fontsize=12,
    )
    fig.tight_layout()
    fig.savefig(path, dpi=160, bbox_inches="tight", facecolor=SURFACE)
    plt.close(fig)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out", type=Path, default=Path("."), help="directory for the picture"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        import matplotlib  # noqa: F401
    except ImportError:
        print(
            "matplotlib is needed for the picture: uv sync --group examples",
            file=sys.stderr,
        )
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    plot(args.out / "reaction-rules-curves.png")
    print(f"Picture written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
