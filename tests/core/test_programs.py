"""Program files: the rules in section 1 of the contract, the folder, and the four real programs"""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from kiln.core.firing import fahrenheit, nominal_s
from kiln.core.programs import Library, ProgramError, check, digest, fill
from tests.contract import shapes as s

from .helpers import FIRINGS, LIBRARY, PROGRAMS, ROOT, seg

FIXTURES = ROOT / "tests/fixtures/contract"
CASES = json.loads((FIXTURES / "commands.json").read_text("utf-8"))["cases"]
SMALL: dict[str, Any] = {
    "format": 1,
    "id": "a",
    "name": "A",
    "segments": [{"rate_c_per_h": None, "target_c": 93.33}],
}


def fixtures(kind: str) -> list[Path]:
    found = sorted((FIXTURES / "programs" / kind).glob("*.json"))
    assert found
    return found


def write(folder: Path, program: dict[str, Any], id: str = "a") -> None:
    (folder / f"{id}.json").write_text(json.dumps(program), "utf-8")


def error(code: str, text: str) -> Any:
    return pytest.raises(ProgramError, check=lambda e: (e.code, e.text) == (code, text))


# ---- checking


@pytest.mark.parametrize("path", fixtures("valid"), ids=lambda p: p.stem)
def test_valid_fixture(path: Path) -> None:
    program = json.loads(path.read_text("utf-8"))
    assert check(program, path.stem) == []
    assert s.mismatches(dict(fill(program)), s.PROGRAM) == []


@pytest.mark.parametrize("path", fixtures("invalid"), ids=lambda p: p.stem)
def test_invalid_fixture(path: Path) -> None:
    fixture = json.loads(path.read_text("utf-8"))
    assert check(fixture["program"]) == fixture["problems"]


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"format": 1.0}, "format must be 1"),
        ({"id": "a\n"}, "id must be 1-32 characters: a-z, 0-9 and _"),
        ({"id": "../a"}, "id must be 1-32 characters: a-z, 0-9 and _"),
        ({"id": "b"}, "id does not match the file name"),
        ({"rev": True}, "rev must be a whole number"),
        ({"rev": -1}, "rev must be a whole number"),
        ({"rev": None}, "rev must be a whole number"),
        ({"name": "x" * 25}, "name must be 1-24 characters"),
        ({"name": "a\nb"}, "name must be 1-24 characters"),
        ({"cone": 6}, "Unknown cone"),
        ({"notes": "x" * 4001}, "notes must be text, up to 4000 characters"),
        ({"notes": "\ud800"}, "notes must be text, up to 4000 characters"),
        ({"cool_to_c": True}, "cool_to_c must be 20 to 300"),
        ({"segments": None}, "A program needs 1 to 20 segments"),
        ({"segments": SMALL["segments"] * 21}, "A program needs 1 to 20 segments"),
        ({"segments": [5]}, "Segment 1: not a segment"),
    ],
)
def test_one_problem(change: dict[str, Any], problem: str) -> None:
    assert check(SMALL | change, "a") == [problem]


RATE = "Segment 1: rate must be 1 to 3000 C/h, or null for full speed"
TARGET = "Segment 1: target must be 20 to 1230 C"
HOLD = "Segment 1: hold must be 0 to 24 h"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"rate_c_per_h": 0}, RATE),
        ({"rate_c_per_h": -60}, RATE),
        ({"rate_c_per_h": True}, RATE),
        ({"rate_c_per_h": "60"}, RATE),
        ({"target_c": True}, TARGET),
        ({"target_c": None}, TARGET),
        ({"target_c": 1230.01}, TARGET),
        ({"target_c": float("nan")}, TARGET),
        ({"target_c": 10**400}, TARGET),
        ({"hold_s": True}, HOLD),
        ({"hold_s": 60.5}, HOLD),
        ({"hold_s": 86401}, HOLD),
        ({"label": None}, "Segment 1: label must be text, up to 60 characters"),
        ({"label": "x" * 61}, "Segment 1: label must be text, up to 60 characters"),
    ],
)
def test_one_segment_problem(change: dict[str, Any], problem: str) -> None:
    assert check(SMALL | {"segments": [SMALL["segments"][0] | change]}) == [problem]


def test_unknown_fields_come_first_in_their_own_part() -> None:
    bad = {"colour": 1, **SMALL, "format": 2, "segments": [{"type": "ramp", "target_c": 1}]}
    assert check(bad) == [
        "Unknown field 'colour'",
        "format must be 1",
        "Segment 1: unknown field 'type'",
        RATE,
        TARGET,
    ]


def test_exactly_72_hours_is_allowed() -> None:
    segments = [seg(None, 20, 86400)] * 3
    assert check(SMALL | {"segments": segments}) == []
    segments.append(seg(None, 20, 1))
    assert check(SMALL | {"segments": segments}) == ["Longer than 72 hours"]


def test_nominal_time() -> None:
    plan = [seg(100, 120, 60), seg(None, 220), seg(100, 120, 10)]
    assert nominal_s(plan) == 3600 + 60 + 1800 + 3600 + 10
    assert nominal_s(plan, 3, 220) == 3610
    # Too hot for the first hold: cools to it at 200 C/h, and climbs from there
    assert nominal_s(plan, 1, 500) == (500 - 120) * 18 + 60 + 1800 + 3600 + 10
    # Nothing to do in segment 1 or 2 without a hold, so segment 3 cools from 500
    assert nominal_s([seg(100, 120), *plan[1:]], 1, 500) == (500 - 120) * 36 + 10


def test_nominal_time_of_a_cool_that_is_already_over() -> None:
    plan = [seg(None, 1200), seg(1, 1199)]
    assert nominal_s(plan, 2, 20) == 0  # not 1179 hours
    assert nominal_s(plan, 2, 1200) == 3600
    plan = [seg(None, 220), seg(50, 120, 60)]
    assert nominal_s(plan, 2, 20) == 7200 + 60  # climbs back for the hold, at the segment's rate


def test_digest_matches_the_fixtures() -> None:
    seen = 0
    for case in CASES:
        reply = case["reply"]
        if "digest" in reply:
            assert digest(reply["program"]) == reply["digest"]
            seen += 1
    assert seen
    assert digest(SMALL) == digest(fill(SMALL))


# ---- the folder


def test_a_bad_file_affects_nothing_else(tmp_path: Path) -> None:
    write(tmp_path, SMALL)
    write(tmp_path, SMALL, "wrong_name")
    (tmp_path / "torn.json").write_text('{"format": 1,')
    (tmp_path / "nan.json").write_text('{"format": NaN}')
    (tmp_path / "list.json").write_text("[]")
    (tmp_path / "latin.json").write_bytes(b'{"name": "\xe9"}')
    (tmp_path / "deep.json").write_text("[" * 200_000)
    (tmp_path / "big.json").write_text(" " * 300_000)
    (tmp_path / "folder.json").mkdir()
    (tmp_path / ".hidden.json").write_text("x")
    (tmp_path / "a.json.deleted").write_text("x")
    library = Library(tmp_path)
    assert [p["id"] for p in library.list_summary()] == ["a"]
    bad = {b["id"]: b["problems"] for b in library.list_bad()}
    assert bad.pop("wrong_name") == ["id does not match the file name"]
    assert set(bad) == {"torn", "nan", "list", "latin", "deep", "big", "folder"}
    for problems in bad.values():
        assert len(problems) == 1 and problems[0].startswith("Can't read the file: ")
        assert str(tmp_path) not in problems[0]
    with error("invalid", "This program has problems") as e:
        library.get("wrong_name")
    assert e.value.problems == ["id does not match the file name"]


def test_missing_folder_is_empty_until_something_is_saved(tmp_path: Path) -> None:
    library = Library(tmp_path / "new")
    assert library.list_summary() == library.list_bad() == []
    library.save(SMALL)
    assert Library(tmp_path / "new").get("a")["rev"] == 1


def test_summary_matches_the_fixture(tmp_path: Path) -> None:
    for path in fixtures("valid"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    listed = next(c["reply"]["programs"] for c in CASES if c["about"] == "List the programs")
    found = Library(tmp_path).list_summary()
    assert listed and all(p in found for p in listed)


def test_saving_fills_rounds_and_raises_rev(tmp_path: Path) -> None:
    library = Library(tmp_path)
    segment = {"rate_c_per_h": 60.004, "target_c": 1204.4444}
    saved = library.save(SMALL | {"segments": [segment], "notes": "°F"})
    assert saved["rev"] == 1
    assert saved["segments"] == [
        {"rate_c_per_h": 60.0, "target_c": 1204.44, "hold_s": 0, "label": ""}
    ]
    on_disk = json.loads((tmp_path / "a.json").read_text("utf-8"))
    assert on_disk == saved and s.mismatches(on_disk, s.PROGRAM) == []
    assert "°F" in (tmp_path / "a.json").read_text("utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]
    assert library.save(saved)["rev"] == 2
    with error("conflict", "Changed somewhere else since you opened it"):
        library.save(saved)
    with error("conflict", "Changed somewhere else since you opened it"):
        library.save(SMALL)  # rev 0, but there is one
    with error("invalid", "This program has problems"):
        library.save(SMALL | {"name": ""})


def test_saving_sees_an_edit_made_in_mainsail(tmp_path: Path) -> None:
    library = Library(tmp_path)
    saved: dict[str, Any] = {**library.save(SMALL)}
    write(tmp_path, saved | {"rev": 7})
    with error("conflict", "Changed somewhere else since you opened it"):
        library.save(saved)


def test_failed_save_leaves_the_old_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    library = Library(tmp_path)
    saved = library.save(SMALL)

    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("os.fsync", full)
    with pytest.raises(OSError):
        library.save(saved)
    assert library.get("a") == Library(tmp_path).get("a") == saved


def test_bad_file_can_be_replaced(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text("x")
    library = Library(tmp_path)
    assert library.save(SMALL)["rev"] == 1
    assert library.list_bad() == []


def test_deleting_and_creating_again_never_reuses_a_rev(tmp_path: Path) -> None:
    library = Library(tmp_path)
    saved = library.save(library.save(SMALL))
    with error("conflict", "Changed somewhere else since you opened it"):
        library.delete("a", 1)
    library.delete("a", 2)
    assert [p.name for p in tmp_path.iterdir()] == ["a.json.deleted"]
    for gone in (lambda: library.get("a"), lambda: library.delete("a", 2)):
        with error("not_found", "No program 'a'"):
            gone()
    with error("conflict", "Changed somewhere else since you opened it"):
        library.save(saved)  # a tab still open on the deleted one
    again = library.save(SMALL)
    assert again["rev"] == 3
    library.delete("a", 3)
    assert library.save(SMALL)["rev"] == 4


@pytest.mark.parametrize("bad", ["x", '{"rev": 1}'])
def test_deleting_a_bad_file_keeps_the_rev_of_the_good_one(tmp_path: Path, bad: str) -> None:
    library = Library(tmp_path)
    good = library.save(library.save(library.save(SMALL)))
    library.delete("a", 3)
    for text in (bad, "y"):  # the second must not push the good one out either
        (tmp_path / "a.json").write_text(text)
        library.reload()
        library.delete("a", 0)
        assert library.list_bad() == []
        assert (tmp_path / "a.json.deleted").read_text() == text  # can be renamed back
        assert json.loads((tmp_path / "a.json.kept").read_text("utf-8")) == good
    assert Library(tmp_path).save(SMALL)["rev"] == 4
    library.delete("a", 4)
    (tmp_path / "a.json").write_text(bad)
    library.delete("a", 0)
    assert library.save(SMALL)["rev"] == 5


def test_deleting_a_bad_file_with_a_higher_rev(tmp_path: Path) -> None:
    library = Library(tmp_path)
    library.save(SMALL)
    library.delete("a", 1)
    write(tmp_path, SMALL | {"rev": 9, "cone": "66"})
    library.delete("a", 0)
    assert [p.name for p in tmp_path.iterdir()] == ["a.json.deleted"]
    assert library.save(SMALL)["rev"] == 10


@pytest.mark.parametrize("change", [{"cone": "6"}, None])
def test_saving_changes_sees_an_edit_made_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any] | None
) -> None:
    """After its first look at the file, and with the same rev, so only the digest tells"""
    library = Library(tmp_path)
    write(tmp_path, SMALL)  # rev 0, which a missing file counts as too
    program = library.load_fresh("a")
    first_look = library.load_fresh

    def edited_after(*args: Any) -> Any:
        found = first_look(*args)
        if change is None:
            (tmp_path / "a.json").unlink()
        else:
            write(tmp_path, SMALL | change)
        return found

    monkeypatch.setattr(library, "load_fresh", edited_after)
    with error("conflict", "This program was edited since the firing started"):
        library.save_changes("a", 0, digest(program), [seg(None, 200)])
    if change is None:
        assert not (tmp_path / "a.json").exists()
    else:
        assert json.loads((tmp_path / "a.json").read_text("utf-8")) == SMALL | change


def test_saving_changes_still_reports_a_bad_plan(tmp_path: Path) -> None:
    library = Library(tmp_path)
    saved = library.save(SMALL)
    with error("invalid", "This program has problems") as e:
        library.save_changes("a", 1, digest(saved), [seg(None, 20, 86400)] * 4)
    assert e.value.problems == ["Longer than 72 hours"]


@pytest.mark.parametrize("left", ["x", "[]", '{"rev": true}', '{"rev": -4}', '{"rev": "9"}'])
def test_unreadable_deleted_file_is_ignored(tmp_path: Path, left: str) -> None:
    (tmp_path / "a.json.deleted").write_text(left)
    assert Library(tmp_path).save(SMALL)["rev"] == 1


def test_start_reads_the_file_again(tmp_path: Path) -> None:
    library = Library(tmp_path)
    saved: dict[str, Any] = {**library.save(SMALL)}
    shown = digest(saved)
    assert library.load_fresh("a") == library.load_fresh("a", 1, shown) == saved
    # An edit in Mainsail leaves rev alone, so only the digest tells
    write(tmp_path, {**saved, "cone": "6"})
    assert library.load_fresh("a", 1)["cone"] == "6" == library.get("a")["cone"]
    for rev, seen in ((1, shown), (2, None)):
        with error("conflict", "This program was changed since you opened it"):
            library.load_fresh("a", rev, seen)
    write(tmp_path, {**saved, "cone": "66"})
    with error("invalid", "This program has problems") as e:
        library.load_fresh("a")
    assert e.value.problems == ["Unknown cone"]
    assert library.list_summary() == [] and library.list_bad()[0]["id"] == "a"
    (tmp_path / "a.json").unlink()
    with error("not_found", "No program 'a'"):
        library.load_fresh("a")
    assert library.list_bad() == []


def test_an_id_is_never_a_path(tmp_path: Path) -> None:
    write(tmp_path, SMALL)
    (tmp_path / "programs").mkdir()
    library = Library(tmp_path / "programs")
    with error("not_found", "No program '../a'"):
        library.load_fresh("../a")
    with error("not_found", "No program '../a'"):
        library.delete("../a", 0)
    assert (tmp_path / "a.json").exists()


def test_what_the_library_hands_out_can_be_edited_freely(tmp_path: Path) -> None:
    library = Library(tmp_path)
    for program in (library.save(SMALL), library.get("a"), library.load_fresh("a")):
        program["segments"][0]["target_c"] = 1200
        assert library.get("a")["segments"][0]["target_c"] == 93.33


# ---- the four programs


def test_the_folder_holds_exactly_the_four() -> None:
    assert LIBRARY.list_bad() == []
    assert sorted(p["id"] for p in LIBRARY.list_summary()) == FIRINGS
    assert sorted(p.name for p in PROGRAMS.iterdir()) == [f"{f}.json" for f in FIRINGS]


@pytest.mark.parametrize("id", FIRINGS)
def test_converted_from_the_fahrenheit_in_the_comments(id: str) -> None:
    source = ROOT / f"config/programs/{id}.cfg"
    if not source.exists():
        pytest.skip("the macros have been deleted")
    comment = re.compile(r"^#\s+\d\. (\d+)°F/hr → (\d+)°F,\s+hold (\d+)([hm]?)", re.M)
    text = source.read_text("utf-8")
    wanted = [
        (int(rate), int(target), int(hold) * {"h": 3600, "m": 60, "": 1}[unit])
        for rate, target, hold, unit in comment.findall(text)
    ]
    p = LIBRARY.get(id)
    assert p["rev"] == 1
    assert wanted == [
        (round((x["rate_c_per_h"] or 0) * 9 / 5), fahrenheit(x["target_c"]), x["hold_s"])
        for x in p["segments"]
    ]
    for x in p["segments"]:  # stored as the contract converts them
        assert x["target_c"] == round((fahrenheit(x["target_c"]) - 32) * 5 / 9, 2)
    macro = re.search(r'segment_targets_c VALUE="(\[.*\])"', text)
    assert macro and json.loads(macro[1]) == [round(x["target_c"]) for x in p["segments"]]


def test_cone_6_is_2200_fahrenheit() -> None:
    assert max(fahrenheit(x["target_c"]) for x in LIBRARY.get(FIRINGS[2])["segments"]) == 2200
