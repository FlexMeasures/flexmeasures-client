"""The curves example: the guide's battery and charger curves, drawn."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "reaction_rules_curves.py"
module_spec = importlib.util.spec_from_file_location("reaction_rules_curves", EXAMPLE)
assert module_spec is not None
assert module_spec.loader is not None
example = importlib.util.module_from_spec(module_spec)
sys.modules[module_spec.name] = example
module_spec.loader.exec_module(example)


def test_the_curves_give_the_setpoints_the_guide_tells():
    """The drawn curves are the guide's: the battery flat between the kink and the limit, the charger jumping to idle past 3.7 kW."""
    battery, p = example.BATTERY, example.BATTERY_PLAN_KW
    assert battery.react_to(p=p, residual=2.0) == pytest.approx(-2.5)
    assert battery.react_to(p=p, residual=0.5) == pytest.approx(p)
    assert battery.react_to(p=p, residual=-2.0) == pytest.approx(p)
    charger, p = example.CHARGER, example.CHARGER_PLAN_KW
    assert charger.react_to(p=p, residual=0.0) == pytest.approx(4.4)
    assert charger.react_to(p=p, residual=2.0) == pytest.approx(2.4)
    assert charger.react_to(p=p, residual=3.5) == pytest.approx(1.4)
    assert charger.react_to(p=p, residual=4.0) == 0.0


def test_the_jump_is_drawn_apart_from_the_line():
    """The charger's jump across its dead zone is drawn as a jump, so no line runs through the dead zone."""
    runs, jumps = example.segments(example.CHARGER, example.CHARGER_SPAN)
    assert jumps == [(3.7, 1.4, 0.0)]
    for run in runs:
        assert not any(0.0 < s < 1.4 for _, s in run)


def test_the_picture_is_written(tmp_path):
    pytest.importorskip("matplotlib")
    assert example.main(["--out", str(tmp_path)]) == 0
    assert (tmp_path / "reaction-rules-curves.png").is_file()
