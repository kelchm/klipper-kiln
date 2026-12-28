"""The same examples used by the web and controller."""

import json
from pathlib import Path

from kiln.panel.menu import Data

FIXTURES = Path(__file__).parents[1] / "fixtures" / "contract"


def status(name: str) -> tuple[Data, float]:
    result = json.loads((FIXTURES / "status" / f"{name}.json").read_text())["result"]
    return result["status"]["kiln"], result["eventtime"]


def library() -> list[Data]:
    cases = json.loads((FIXTURES / "commands.json").read_text())["cases"]
    programs: list[Data] = next(
        c["reply"]["programs"] for c in cases if c["method"].endswith(".programs")
    )
    for p in programs:
        path = FIXTURES / "programs" / "valid" / f"{p['id']}.json"
        p["plan"] = json.loads(path.read_text())["segments"]
    return programs
