"""What each command takes, and what it replies (docs/contract.md, section 4). No Klipper."""

import math
from typing import Any

STALE = "The kiln has changed since this was shown, so nothing was done"
BUG = "Something went wrong inside the controller"

Reply = dict[str, Any]

NUMBER, WHOLE, TEXT, ANYTHING = "a number", "a whole number", "text", ""
# name: ({required: type}, {optional: type})
FIRING: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "start": ({"program": TEXT}, {"segment": WHOLE, "rev": WHOLE, "digest": TEXT}),
    "manual": ({"target_c": NUMBER}, {"hold_s": NUMBER}),
    "abort": ({}, {}),
    "pause": ({}, {}),
    "resume": ({}, {}),
    "skip": ({}, {}),
    "adjust_hold": ({"delta_s": NUMBER}, {}),
    "adjust_target": ({"delta_c": NUMBER}, {}),
    "acknowledge": ({}, {}),
    "clear_fault": ({}, {}),
    "save_changes": ({}, {}),
}
NOTES = ("rev", "title", "load", "notes", "started", "cones", "exclude")
LIBRARY: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "programs": ({}, {}),
    "program_get": ({"id": TEXT}, {}),
    "program_save": ({"program": ANYTHING}, {}),
    "program_delete": ({"id": TEXT, "rev": WHOLE}, {}),
    "record_notes": ({"id": WHOLE, **dict.fromkeys(NOTES, ANYTHING)}, {}),
    "record_delete": ({"id": WHOLE}, {}),
    "set_clock": ({"unix": NUMBER}, {}),
}


class Failed(Exception):
    """Why a command wasn't done, as one of the contract's error codes"""

    def __init__(self, code: str, text: str, problems: list[str] | None = None) -> None:
        super().__init__(text)
        self.code, self.text, self.problems = code, text, problems or []


def done(change: int, extra: dict[str, Any] | None = None) -> Reply:
    return {"ok": True, "change": change, "error": None, **(extra or {})}


def failed(change: int, code: str, text: str, problems: list[str] | None = None) -> Reply:
    error = {"code": code, "text": text, "problems": problems or []}
    return {"ok": False, "change": change, "error": error}


def _is(value: Any, kind: str) -> bool:
    if kind == TEXT:
        return isinstance(value, str)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return kind == ANYTHING
    if kind == WHOLE:
        return isinstance(value, int)
    try:
        return math.isfinite(value)
    except OverflowError:  # a whole number too big for a float
        return False


def _from_text(value: str, kind: str) -> Any:
    try:
        return int(value) if kind == WHOLE else float(value) if kind == NUMBER else value
    except ValueError:
        return value  # `_is` will refuse it


def arguments(name: str, given: dict[str, Any], as_text: bool = False) -> dict[str, Any]:
    """The checked arguments. `as_text`: they come from g-code, where everything is text."""
    required, optional = (FIRING | LIBRARY)[name]
    if name in FIRING:
        optional = {**optional, "expect_change": WHOLE}
    kinds = required | optional
    args = {}
    for key, value in given.items():
        if key not in kinds:
            raise Failed("bad_request", f"Unknown argument '{key}'")
        args[key] = _from_text(value, kinds[key]) if as_text else value
        if not _is(args[key], kinds[key]):
            raise Failed("bad_request", f"{key} must be {kinds[key]}")
    for key in required:
        if key not in args:
            raise Failed("bad_request", f"{key} is missing")
    return args
