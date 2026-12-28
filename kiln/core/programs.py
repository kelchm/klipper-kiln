"""Program files: one JSON file each, checked when read and when saved. The rules and texts are in
docs/contract.md, section 1. No Klipper."""

import copy
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, cast

from .firing import Limits, Program, Segment, nominal_s

ID = re.compile(r"[a-z0-9][a-z0-9_]{0,31}")
CONES = [f"0{n}" for n in range(22, 0, -1)] + [str(n) for n in range(1, 11)]
FIELDS = ("format", "id", "rev", "name", "cone", "notes", "cool_to_c", "segments")
SEGMENT_FIELDS = ("rate_c_per_h", "target_c", "hold_s", "label")
MAX_BYTES = 256 * 1024  # far above any valid program
LIMITS = Limits()


class ProgramError(Exception):
    """`code` is not_found, conflict or invalid, as in a command's reply"""

    def __init__(self, code: str, text: str, problems: list[str] | None = None) -> None:
        super().__init__(text)
        self.code, self.text, self.problems = code, text, problems or []


def invalid(problems: list[str]) -> ProgramError:
    return ProgramError("invalid", "This program has problems", problems)


def not_found(id: str) -> ProgramError:
    return ProgramError("not_found", f"No program '{id}'")


# ---- checking


def _number(v: Any, low: float, high: float) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and low <= v <= high


def _whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _text(v: Any, most: int) -> bool:
    # Half a surrogate pair can be written in JSON but not saved as UTF-8
    return isinstance(v, str) and len(v) <= most and not re.search("[\ud800-\udfff]", v)


def check(program: Any, file_id: str | None = None, limits: Limits = LIMITS) -> list[str]:
    """Every problem, not just the first. `file_id`: the file's name, if it came from one."""
    if not isinstance(program, dict):
        return ["Not a program"]
    p = program
    bad = [f"Unknown field '{k}'" for k in p if k not in FIELDS]
    if not _whole(p.get("format")) or p["format"] != 1:
        bad.append("format must be 1")
    if not isinstance(p.get("id"), str) or not ID.fullmatch(p["id"]):
        bad.append("id must be 1-32 characters: a-z, 0-9 and _")
    elif file_id is not None and p["id"] != file_id:
        bad.append("id does not match the file name")
    if not _whole(p.get("rev", 0)):
        bad.append("rev must be a whole number")
    if not _text(p.get("name"), 24) or not p["name"] or not p["name"].isprintable():
        bad.append("name must be 1-24 characters")
    if p.get("cone") is not None and p["cone"] not in CONES:
        bad.append("Unknown cone")
    if not _text(p.get("notes", ""), 4000):
        bad.append("notes must be text, up to 4000 characters")
    if p.get("cool_to_c") is not None and not _number(p["cool_to_c"], 20, 300):
        bad.append("cool_to_c must be 20 to 300")
    segments = p.get("segments")
    if not isinstance(segments, list) or not 1 <= len(segments) <= limits.max_segments:
        return [*bad, f"A program needs 1 to {limits.max_segments} segments"]
    for n, segment in enumerate(segments, 1):
        bad += [f"Segment {n}: {problem}" for problem in _check_segment(segment, limits)]
    if not bad and nominal_s(fill(p)["segments"]) > limits.max_program_s:
        bad.append(f"Longer than {limits.max_program_s // 3600} hours")
    return bad


def _check_segment(s: Any, lim: Limits) -> list[str]:
    if not isinstance(s, dict):
        return ["not a segment"]
    bad = [f"unknown field '{k}'" for k in s if k not in SEGMENT_FIELDS]
    # null means full speed, so a missing rate must not
    rate = s.get("rate_c_per_h", 0)
    if rate is not None and not _number(rate, lim.min_rate_c_per_h, lim.max_rate_c_per_h):
        low, high = lim.min_rate_c_per_h, lim.max_rate_c_per_h
        bad.append(f"rate must be {low:.0f} to {high:.0f} C/h, or null for full speed")
    if not _number(s.get("target_c"), lim.min_target_c, lim.max_target_c):
        bad.append(f"target must be {lim.min_target_c:.0f} to {lim.max_target_c:.0f} C")
    if not _whole(s.get("hold_s", 0)) or s.get("hold_s", 0) > lim.max_hold_s:
        bad.append(f"hold must be 0 to {lim.max_hold_s // 3600} h")
    if not _text(s.get("label", ""), 60):
        bad.append("label must be text, up to 60 characters")
    return bad


def fill(program: dict[str, Any] | Program) -> Program:
    """A copy of a checked program with the left-out fields filled in"""
    p = copy.deepcopy(cast(dict[str, Any], program))
    full = {"rev": 0, "cone": None, "notes": "", "cool_to_c": None, **p}
    full["segments"] = [{"hold_s": 0, "label": "", **s} for s in p["segments"]]
    return cast(Program, {k: full[k] for k in FIELDS})


def digest(program: dict[str, Any] | Program) -> str:
    """Says exactly which program was shown. Worked out on every read, never in the file."""
    canonical = json.dumps(fill(program), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


# ---- files


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _parse(path: Path) -> Any:
    """Raises FileNotFoundError, or ValueError with the reason in plain words"""
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("it is too big")
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise ValueError(e.strerror or "it can't be opened") from e
    except RecursionError as e:
        raise ValueError("it is nested too deeply") from e
    if not isinstance(parsed, dict):
        raise ValueError("it is not a JSON object")
    return parsed


def _rev_in(path: Path) -> int:
    """The rev in a file that may be bad or missing: then 0"""
    try:
        rev = _parse(path).get("rev")
    except (FileNotFoundError, ValueError):
        return 0
    return rev if _whole(rev) else 0


class Library:
    """The programs folder. `get`, `list_summary` and `bad` use what was last read. Everything else
    waits for the SD card, so call it outside the control tick, one call at a time."""

    def __init__(self, folder: str | Path, limits: Limits = LIMITS) -> None:
        self.folder, self.limits = Path(folder), limits
        self._good: dict[str, Program] = {}
        self._bad: dict[str, list[str]] = {}
        self.reload()

    def reload(self) -> None:
        """Read every file. A bad one is listed with its problems and affects no other."""
        files = self.folder.glob("*.json") if self.folder.is_dir() else []
        good: dict[str, Program] = {}
        bad: dict[str, list[str]] = {}
        for id in sorted(f.stem for f in files if not f.name.startswith(".")):
            try:
                good[id] = self._read(id)
            except ProgramError as e:
                if e.code == "invalid":  # else it went away just now
                    bad[id] = e.problems
        self._good, self._bad = good, bad

    def get(self, id: str) -> Program:
        if id in self._bad:
            raise invalid(self._bad[id])
        if id not in self._good:
            raise not_found(id)
        return copy.deepcopy(self._good[id])

    def list_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "id": id,
                "rev": p["rev"],
                "digest": digest(p),
                "name": p["name"],
                "cone": p["cone"],
                "peak_c": max(s["target_c"] for s in p["segments"]),
                "nominal_s": round(nominal_s(p["segments"])),
                "segments": len(p["segments"]),
            }
            for id, p in self._good.items()
        ]

    def list_bad(self) -> list[dict[str, Any]]:
        return [{"id": id, "problems": list(problems)} for id, problems in self._bad.items()]

    def load_fresh(self, id: str, rev: int | None = None, digest: str | None = None) -> Program:
        """For `start`: read the file again, and refuse if it isn't the one that was shown"""
        program = self._reread(id)
        if rev not in (None, program["rev"]) or digest not in (None, _digest(program)):
            raise ProgramError("conflict", "This program was changed since you opened it")
        return copy.deepcopy(program)

    def save(self, program: dict[str, Any] | Program, digest: str | None = None) -> Program:
        """`rev` is the one the edit started from, 0 for a new program. `digest`, if given, must
        still be the file's too. Returns it as saved."""
        problems = check(program, limits=self.limits)
        if problems:
            raise invalid(problems)
        new = fill(program)
        for s in new["segments"]:
            s["target_c"] = round(float(s["target_c"]), 2)
            if s["rate_c_per_h"] is not None:
                s["rate_c_per_h"] = round(float(s["rate_c_per_h"]), 2)
        problems = check(new, limits=self.limits)  # rounding a rate can pass 72 hours
        if problems:
            raise invalid(problems)
        id, sent = str(new["id"]), new["rev"] or 0
        now = self._now(id)
        if sent != (now["rev"] or 0 if now else 0) or (
            digest is not None and (now is None or digest != _digest(now))
        ):
            raise ProgramError("conflict", "Changed somewhere else since you opened it")
        new["rev"] = (sent or self._deleted_rev(id)) + 1
        self._write(id, new)
        self._remember(id, new)
        return copy.deepcopy(new)

    def save_changes(self, id: str, rev: int, digest: str, segments: list[Segment]) -> Program:
        """Put a firing's plan in its file. `rev` and `digest` are the file's as the firing knows
        it: as started, or as last saved from this firing."""
        edited = ProgramError("conflict", "This program was edited since the firing started")
        try:
            program = self.load_fresh(id, rev, digest)
        except ProgramError as e:
            if e.code == "not_found":
                raise ProgramError("not_found", "This program was deleted") from e
            raise edited from e
        program["segments"] = segments
        try:
            return self.save(program, digest)
        except ProgramError as e:
            if e.code == "conflict":
                raise edited from e
            raise

    def delete(self, id: str, rev: int) -> None:
        """The file stays as <id>.json.deleted, so it can be renamed back. One deleted earlier
        with a higher rev, as when a bad file is deleted now, stays too, as <id>.json.kept."""
        if not ID.fullmatch(id) or not self._path(id).exists():
            self._forget(id)
            raise not_found(id)
        now = self._now(id)
        if rev != (now["rev"] or 0 if now else 0):
            raise ProgramError("conflict", "Changed somewhere else since you opened it")
        path, deleted, kept = self._path(id), self._deleted_path(id), self._kept_path(id)
        if _rev_in(deleted) > max(_rev_in(path), _rev_in(kept)):
            os.replace(deleted, kept)
        os.replace(path, deleted)
        self._forget(id)

    # ---- inside

    def _path(self, id: str) -> Path:
        return self.folder / f"{id}.json"

    def _deleted_path(self, id: str) -> Path:
        return self.folder / f"{id}.json.deleted"

    def _kept_path(self, id: str) -> Path:
        return self.folder / f"{id}.json.kept"

    def _read(self, id: str) -> Program:
        try:
            parsed = _parse(self._path(id))
        except FileNotFoundError as e:
            raise not_found(id) from e
        except ValueError as e:
            raise invalid([f"Can't read the file: {e}"]) from e
        problems = check(parsed, id, self.limits)
        if problems:
            raise invalid(problems)
        return fill(parsed)

    def _reread(self, id: str) -> Program:
        if not ID.fullmatch(id):  # never a path
            raise not_found(id)
        try:
            program = self._read(id)
        except ProgramError as e:
            self._forget(id)
            if e.code == "invalid":
                self._bad = dict(sorted({**self._bad, id: e.problems}.items()))
            raise
        self._remember(id, program)
        return program

    def _now(self, id: str) -> Program | None:
        """None if there is no file, or a bad one, so that it can be replaced"""
        try:
            return self._reread(id)
        except ProgramError:
            return None

    def _deleted_rev(self, id: str) -> int:
        """So that deleting and creating again never uses a rev twice"""
        return max(_rev_in(self._deleted_path(id)), _rev_in(self._kept_path(id)))

    def _write(self, id: str, program: Program) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self._path(id)
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(program, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)

    # Replaced, never edited, because the panel may be reading them in another thread

    def _remember(self, id: str, program: Program) -> None:
        self._good = dict(sorted({**self._good, id: program}.items()))
        self._bad = {k: v for k, v in self._bad.items() if k != id}

    def _forget(self, id: str) -> None:
        self._good = {k: v for k, v in self._good.items() if k != id}
        self._bad = {k: v for k, v in self._bad.items() if k != id}


_digest = digest  # `load_fresh` has an argument of that name
