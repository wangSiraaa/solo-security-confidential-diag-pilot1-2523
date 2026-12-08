"""Keep the standalone baseline checks executable from the offline runner."""

from __future__ import annotations

import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_precursor_baseline_script_resolves_same_receipt() -> None:
    runpy.run_path(str(ROOT / "baseline_checks" / "precursor.py"), run_name="__main__")


def test_projection_baseline_script_marker_independence() -> None:
    runpy.run_path(str(ROOT / "baseline_checks" / "projection.py"), run_name="__main__")
