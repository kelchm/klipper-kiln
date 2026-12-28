"""Checks every fixture against docs/contract.md. The fixtures are what the module, the panel and
the web page are built against, so they must be right and stay complete."""

import hashlib
import importlib
import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from . import shapes as s

ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests/fixtures/contract"
CONTRACT = (ROOT / "docs/contract.md").read_text(encoding="utf-8")
REQUIRED_STATUS = {
    "idle",
    "ramp",
    "hold",
    "waiting",
    "levelled_off",
    "paused",
    "cooling",
    "complete",
    "fault",
    "interrupted",
    "restarted_fault",
    "stale",
}


def no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def loads(raw: str) -> Any:
    return json.loads(raw, parse_constant=no_constant)


def load(name: str) -> Any:
    return loads((FIXTURES / name).read_text(encoding="utf-8"))


def names(folder: str) -> list[str]:
    return sorted(p.stem for p in (FIXTURES / folder).glob("*.json"))


STATUS = {n: load(f"status/{n}.json") for n in names("status")}
KILN = {n: f["result"]["status"]["kiln"] for n, f in STATUS.items()}
EVENTS = load("events.json")["events"]
CASES = load("commands.json")["cases"]
EXPECTED = load("records_expected.json")

each_status = pytest.mark.parametrize("name", STATUS)
each_case = pytest.mark.parametrize("case", CASES, ids=lambda c: c["about"])
each_record = pytest.mark.parametrize("name", EXPECTED)


def test_no_fixture_is_overlooked() -> None:
    known = {"events.json", "commands.json", "records_expected.json"}
    known |= {f"status/{n}.json" for n in STATUS}
    known |= {
        f"programs/{kind}/{n}.json"
        for kind in ("valid", "invalid")
        for n in names(f"programs/{kind}")
    }
    known |= {"records/index.json", "records/0001.notes.json"}
    known |= {f"records/{n}.jsonl" for n in EXPECTED}
    assert {p.relative_to(FIXTURES).as_posix() for p in FIXTURES.rglob("*") if p.is_file()} == known


@pytest.mark.parametrize("package", ["kiln", "kiln.core", "kiln.panel", "sim"])
def test_packages_import(package: str) -> None:
    importlib.import_module(package)


def test_contract_documents_every_name() -> None:
    documented = [*s.PROGRAM, *s.SEGMENT, *s.STATUS, *s.LIMITS, *s.EVENT, *s.EVENT_FIELDS]
    documented += [*s.COMMANDS, *s.ERROR_CODES, *s.FAULTS, *s.ABORT_REASONS, *s.RESTART_REASONS]
    documented += [*s.RECORD_LINES, *s.SUMMARY, *s.NOTES, *s.INDEX_ENTRY, *s.CLOCK_RANK]
    documented += [a for required, optional, _ in s.COMMANDS.values() for a in required | optional]
    documented += [f for shape in (s.EVENT_FIELDS | s.RECORD_LINES).values() for f in shape]
    assert [n for n in documented if f"`{n}`" not in CONTRACT and f'"{n}"' not in CONTRACT] == []


# ---- programs


def problems(program: dict[str, Any]) -> list[str]:
    """Which fields break the contract, without the wording"""
    segments = program.get("segments")
    found = s.mismatches(s.PROGRAM_DEFAULTS | program, s.PROGRAM | {"segments": s.list_of(s.flag)})
    found = [f for f in found if not f.startswith("wrong segments")]
    if not isinstance(segments, list) or not 1 <= len(segments) <= 20:
        return [*found, "segment count"]
    for n, segment in enumerate(segments, 1):
        found += [f"{n}: {m}" for m in s.mismatches(s.SEGMENT_DEFAULTS | segment, s.SEGMENT)]
    if not found and nominal_s(segments) > 72 * 3600:
        found.append("too long")
    return found


def nominal_s(segments: list[dict[str, Any]], start: int = 1, at: float = 20.0) -> float:
    total, before = 0.0, segments[start - 2]["target_c"] if start > 1 else 0.0
    for segment in segments[start - 1 :]:
        target = segment["target_c"]
        if target > at or target < before:
            total += abs(target - at) / (segment["rate_c_per_h"] or 200) * 3600
            at = target
        before = target
        total += segment.get("hold_s", 0)
    return total


def digest(program: dict[str, Any]) -> str:
    """Of the program as loaded: left-out fields are filled in"""
    segments = [s.SEGMENT_DEFAULTS | x for x in program["segments"]]
    whole = s.PROGRAM_DEFAULTS | program | {"segments": segments}
    canonical = json.dumps(whole, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


@pytest.mark.parametrize("name", names("programs/valid"))
def test_valid_program(name: str) -> None:
    program = load(f"programs/valid/{name}.json")
    assert problems(program) == []
    assert program["id"] == name


@pytest.mark.parametrize("name", names("programs/invalid"))
def test_invalid_program(name: str) -> None:
    fixture = load(f"programs/invalid/{name}.json")
    assert len(problems(fixture["program"])) == len(fixture["problems"]) > 0
    for problem in fixture["problems"]:  # the wording is part of the contract
        generic = problem.replace("Segment 1:", "Segment 2:")
        if "nknown field" in generic:
            generic = generic.split("'")[0] + "'x'"
        assert f"`{generic}`" in CONTRACT


def f_to_c(f: float) -> float:
    return round((f - 32) * 5 / 9, 2)


def test_every_whole_fahrenheit_survives() -> None:
    for f in range(68, 2247):
        assert round(f_to_c(f) * 9 / 5 + 32) == f
    for rate in range(2, 5401):
        assert round(round(rate * 5 / 9, 2) * 9 / 5) == rate


def segments_in(value: Any) -> list[dict[str, Any]]:
    """Every segment anywhere in a fixture"""
    if isinstance(value, dict):
        own = [value] if "rate_c_per_h" in value and "target_c" in value else []
        return own + [x for v in value.values() for x in segments_in(v)]
    return [x for v in value for x in segments_in(v)] if isinstance(value, list) else []


def test_fixture_targets_and_rates_are_whole_fahrenheit() -> None:
    valid = [load(f"programs/valid/{n}.json") for n in names("programs/valid")]
    found = segments_in([valid, list(KILN.values()), EVENTS, *(lines(n)[0] for n in EXPECTED)])
    assert len(found) > 50
    for segment in found:
        f = round(segment["target_c"] * 9 / 5 + 32)
        assert f_to_c(f) == segment["target_c"]
        rate = segment["rate_c_per_h"]
        assert rate is None or round(round(rate * 9 / 5) * 5 / 9, 2) == rate


# ---- status


def test_every_required_status_exists() -> None:
    assert set(STATUS) >= REQUIRED_STATUS
    assert {k["state"] for k in KILN.values()} == s.STATES


@each_status
def test_status_shape(name: str) -> None:
    assert s.mismatches(KILN[name], s.STATUS) == []


@each_status
def test_status_agrees_with_itself(name: str) -> None:
    k = KILN[name]
    heating = k["state"] in s.HEATING
    assert k["contactor"] == heating
    assert (k["setpoint_c"] is not None) == heating
    assert (k["target_range_c"] is not None) == heating
    assert heating or (k["duty"], k["hold_left_s"], k["waiting"], k["paused"]) == (
        0,
        0,
        False,
        False,
    )
    assert (k["fault"] is not None) == (k["state"] == "fault")
    assert (k["pause_left_s"] > 0) == k["paused"]
    assert not k["cooling_ramp"] or k["state"] == "ramp"
    assert (k["ended_by"] is not None) == (k["outcome"] == "aborted")
    assert k["state"] != "complete" or k["outcome"] == "finished"
    hot = k["heatsink_c"] is not None and k["heatsink_c"] > k["limits"]["heatsink_warn_c"]
    assert k["heatsink_warn"] == hot

    fired = k["name"] is not None
    for key in ("start_segment", "start_c", "segment", "peak_c", "segment_start_c"):
        assert (k[key] is not None) == fired, key
    assert bool(k["plan"]) == fired
    assert (k["program"] is None) == (k["rev"] is None)
    if fired:
        assert (k["outcome"] is None) == heating
    else:  # only a fault from before a restart
        assert k["outcome"] == ("fault" if k["fault"] else None)
    if fired:
        assert 1 <= k["start_segment"] <= k["segment"] <= len(k["plan"])
        timed_out = k["fault"] is not None and k["fault"]["code"] == "run_time"
        assert (k["elapsed_s"] >= k["limit_s"]) == timed_out
        assert all(1 <= x["segment"] <= len(k["plan"]) for x in k["short"])
    if k["state"] == "hold":
        level, target = k["levelled_off_c"], k["plan"][k["segment"] - 1]["target_c"]
        assert k["setpoint_c"] == (target if level is None else level)
    if heating:
        hold_s = k["plan"][k["segment"] - 1]["hold_s"]
        assert k["hold_left_s"] <= hold_s
        assert k["state"] == "hold" or k["hold_left_s"] == hold_s
        assert abs(k["setpoint_c"] - k["temp_c"]) <= k["limits"]["holdback_c"]


def hold_extension_s(initial_plan: list[dict[str, Any]], hold_events: list[dict[str, Any]]) -> int:
    """What the hold changes, oldest first, add to limit_s: only time above each segment's longest
    hold so far."""
    peak = [x["hold_s"] for x in initial_plan]
    total = 0
    for e in hold_events:
        i = e["segment"] - 1
        total += max(0, e["new"] - peak[i])
        peak[i] = max(peak[i], e["new"])
    return total


@each_status
def test_run_time_limit(name: str) -> None:
    """Fixed at the start. Only a hold longer than any before moves it, never a pause."""
    k = KILN[name]
    plan = [dict(x) for x in k["plan"]]
    holds = [e for e in k["events"] if e["event"] == "adjusted" and e["what"] == "hold_s"]
    for e in reversed(holds):  # back to the program as started
        plan[e["segment"] - 1]["hold_s"] = e["old"]
    at_start = 0
    if plan:
        at_start = round(3 * 3600 + 1.5 * nominal_s(plan, k["start_segment"], k["start_c"]))
    assert k["limit_s"] == at_start + hold_extension_s(plan, holds)


@pytest.mark.parametrize(
    ("holds", "added"),
    [
        ([600, 300], 0),
        ([600, 300, 600], 0),
        ([600, 300, 600, 300, 600, 300, 600], 0),
        ([600, 900], 300),
        ([600, 300, 900, 300, 900], 300),
    ],
)
def test_only_a_new_longest_hold_extends_the_limit(holds: list[int], added: int) -> None:
    # Segment 1 is longer and never changes: each segment has its own longest hold.
    plan = [{"hold_s": 3600}, {"hold_s": holds[0]}]
    events = [{"segment": 2, "old": a, "new": b} for a, b in itertools.pairwise(holds)]
    assert hold_extension_s(plan, events) == added


def test_a_pause_does_not_move_the_limit() -> None:
    assert KILN["paused"]["elapsed_s"] > KILN["ramp"]["elapsed_s"]
    assert KILN["paused"]["limit_s"] == KILN["ramp"]["limit_s"] == 89468
    assert KILN["hold"]["changed"] and KILN["hold"]["limit_s"] == 89468 + 600


@each_status
def test_actions_follow_the_table(name: str) -> None:
    k = KILN[name]
    ready = {"start", "manual"} if k["sensor"]["valid"] else set()
    expected = {
        "idle": ready,
        "cooling": ready,
        "complete": ready | {"acknowledge"},
        "fault": {"clear_fault"},
    }.get(
        k["state"],
        {"abort", "skip", "adjust_hold", "adjust_target", "resume" if k["paused"] else "pause"},
    )
    if k["interrupted"] and k["state"] != "fault":
        expected = expected | {"acknowledge"}
    if k["changed"] and k["program"]:
        expected = expected | {"save_changes"}
    assert set(k["actions"]) == expected
    assert len(k["actions"]) == len(expected)


def assert_counted(events: list[dict[str, Any]]) -> None:
    changes = [e["change"] for e in events]
    assert changes == list(range(changes[0], changes[0] + len(changes)))


@each_status
def test_status_events(name: str) -> None:
    k = KILN[name]
    if k["events"]:
        assert_counted(k["events"])
        assert k["events"][-1]["change"] == k["change"]
        assert k["events"][-1]["segment"] == k["segment"]


def test_event_list_is_shown_full() -> None:
    assert max(len(k["events"]) for k in KILN.values()) < 16 <= len(EVENTS)


@each_status
def test_freshness(name: str) -> None:
    fixture, k = STATUS[name], KILN[name]
    age = fixture["result"]["eventtime"] - k["tick_mono_s"]
    sensor = k["sensor"]
    stale = age > 3
    live = not stale and sensor["valid"] and sensor["age_s"] + age <= 3
    assert age >= 0
    assert sensor["valid"] == (sensor["age_s"] is not None and sensor["age_s"] <= 3)
    assert fixture["expect"] == {"stale": stale, "reading_live": live}


def test_stale_fixture_differs_only_in_age() -> None:
    assert KILN["stale"] == KILN["hold"]
    assert [n for n, f in STATUS.items() if f["expect"]["stale"]] == ["stale"]


def test_special_states() -> None:
    assert KILN["waiting"]["waiting"]
    assert KILN["paused"]["paused"]
    assert KILN["levelled_off"]["levelled_off_c"] is not None
    assert KILN["complete"]["short"]  # a missed target is still shown at the end
    assert KILN["interrupted"]["interrupted"] and KILN["interrupted"]["name"] is None
    both = KILN["restarted_fault"]  # the fault comes first, the interruption stays visible
    assert both["fault"] and both["interrupted"] and both["name"] is None and not both["events"]
    assert KILN["manual"]["program"] is None and KILN["manual"]["name"] == "Manual"
    assert KILN["controlled_cooling"]["cooling_ramp"]
    assert not KILN["reading_lost"]["sensor"]["valid"] and KILN["reading_lost"]["contactor"]


# ---- events


def test_events() -> None:
    assert [e for e in EVENTS if not s.is_event(e)] == []
    assert {e["event"] for e in EVENTS} == set(s.EVENT_FIELDS)
    assert_counted(EVENTS)
    assert {e["again"] for e in EVENTS if e["event"] == "levelled_off"} == {True, False}


def test_adjusted_plan_holds_the_new_value() -> None:
    adjusted = [e for e in EVENTS if e["event"] == "adjusted"]
    assert {e["what"] for e in adjusted} == {"hold_s", "target_c"}
    for e in adjusted:
        assert e["plan"][e["segment"] - 1][e["what"]] == e["new"] != e["old"]
        assert s.SEGMENT[e["what"]](e["new"]) and s.SEGMENT[e["what"]](e["old"])


# ---- commands


@each_case
def test_command_reply(case: dict[str, Any]) -> None:
    before = KILN[case["given"]]["change"]
    name = case["method"].removeprefix("printer.kiln.")
    required, optional, extra = s.COMMANDS[name]
    params, reply = case["params"], case["reply"]
    error = reply["error"]

    assert reply["ok"] == (error is None)
    assert set(reply) == {"ok", "change", "error"} | (extra if reply["ok"] else set())
    if error:
        assert set(error) == {"code", "text", "problems"}
        assert error["code"] in s.ERROR_CODES
        assert bool(error["problems"]) == (error["code"] == "invalid")
        assert "\n" not in error["text"] and not error["text"].endswith(".")
        assert reply["change"] == before
    else:
        assert reply["change"] >= before

    if name in s.FIRING_COMMANDS:
        optional = optional | {"expect_change"}
    allowed = required | optional
    if not error or error["code"] != "bad_request":
        assert required <= set(params) <= allowed
    if name != "abort":
        old_view = params.get("expect_change", before) != before
        assert old_view == (error is not None and error["code"] == "stale")

    if case["gcode"] is None:
        assert name not in s.FIRING_COMMANDS
    else:
        words = [f"KILN_{name.upper()}", *(f"{k.upper()}={v}" for k, v in params.items())]
        assert case["gcode"].split(" ") == words


def test_every_command_works_and_every_error_is_shown() -> None:
    def name(case: dict[str, Any]) -> str:
        return str(case["method"]).removeprefix("printer.kiln.")

    assert {name(c) for c in CASES if c["reply"]["ok"]} == set(s.COMMANDS)
    assert {c["reply"]["error"]["code"] for c in CASES if c["reply"]["error"]} == s.ERROR_CODES


def test_abort_is_always_accepted() -> None:
    aborts = [c for c in CASES if c["method"] == "printer.kiln.abort"]
    assert all(c["reply"]["ok"] for c in aborts)
    old = [c for c in aborts if c["params"].get("expect_change", 1e9) < KILN[c["given"]]["change"]]
    assert old and all(c["reply"]["change"] > KILN[c["given"]]["change"] for c in old)


def test_start_checks_rev_and_digest_against_the_file() -> None:
    refused = set()
    for case in CASES:
        error, params = case["reply"]["error"], case["params"]
        if not case["method"].endswith(".start") or (error and error["code"] != "conflict"):
            continue
        program = load(f"programs/valid/{params['program']}.json")
        shown = {k: params[k] for k in ("rev", "digest") if k in params}
        file = {"rev": program["rev"], "digest": digest(program)}
        assert s.digest(shown.get("digest", file["digest"]))
        differs = {k for k in shown if shown[k] != file[k]}
        assert bool(differs) == bool(error)
        refused.add(frozenset(differs))
    # Nothing different, both, and an edit in Mainsail that left rev alone
    assert refused == {frozenset(), frozenset({"rev", "digest"}), frozenset({"digest"})}


def test_digest_follows_every_edit() -> None:
    program = load("programs/valid/drying.json")
    filled = s.PROGRAM_DEFAULTS | program
    assert digest(filled) == digest(program)
    assert digest(filled | {"rev": 1}) != digest(program)
    hotter = [{**program["segments"][0], "target_c": 98.89}]
    assert digest(filled | {"segments": hotter}) != digest(program)


def test_command_payloads() -> None:
    recreated = 0
    for case in CASES:
        reply = case["reply"]
        if "program" in reply:
            assert s.mismatches(reply["program"], s.PROGRAM) == []
        if case["method"].endswith("program_save") and reply["ok"]:
            sent, deleted = case["params"]["program"]["rev"], case.get("deleted_rev", 0)
            assert reply["program"]["rev"] == (sent or deleted) + 1
            recreated += deleted > 0
        if "digest" in reply:
            assert reply["digest"] == digest(reply["program"])
            assert "digest" not in reply["program"]  # it is never in the file
        if case["method"].endswith("record_notes"):
            notes = {k: v for k, v in case["params"].items() if k != "id"}
            assert s.mismatches(notes, s.NOTES) == []
        for listed in reply.get("programs", []):
            program = load(f"programs/valid/{listed['id']}.json")
            assert listed == {
                **{k: program[k] for k in ("id", "rev", "name", "cone")},
                "peak_c": max(x["target_c"] for x in program["segments"]),
                "nominal_s": round(nominal_s(program["segments"])),
                "segments": len(program["segments"]),
                "digest": digest(program),
            }
    assert recreated


# ---- records


def lines(name: str) -> list[Any]:
    """The lines that parse. Only the last one of an open record may be torn."""
    raw = (FIXTURES / f"records/{name}.jsonl").read_text(encoding="utf-8")
    whole, torn = raw.rsplit("\n", 1)
    assert bool(torn) == bool(EXPECTED[name]["skipped_lines"])
    if torn:
        with pytest.raises(ValueError):
            loads(torn)
    return [loads(line) for line in whole.split("\n")]


def named(found: list[Any], *kinds: str) -> list[dict[str, Any]]:
    return [x for x in found if isinstance(x, dict) and x["e"] in kinds]


@each_record
def test_record_lines(name: str) -> None:
    found = lines(name)
    assert found[0]["id"] == int(name)
    check_lines(found)


def check_lines(found: list[Any]) -> None:
    assert found[0]["e"] == "begin" and found[0]["t"] == 0
    assert len(named(found, "begin")) == 1
    ended = False
    for x in found:
        if isinstance(x, list):
            t, temp, setpoint, duty, heatsink = x
            assert s.whole(t) and t % 10 == 0 and s.between(0, 1)(duty)
            assert all(v is None or s.num(v) for v in (temp, setpoint, heatsink))
        elif x["e"] in s.EVENT_FIELDS:
            event = {("event" if k == "e" else k): v for k, v in x.items() if k != "t"}
            assert s.is_event(event), x
        else:
            late = ended and x["e"] == "clock"
            shape = s.LATE_CLOCK if late else s.RECORD_LINES[x["e"]]
            assert s.mismatches(x, {"t": s.num, "e": s.text, **shape}) == []
            assert not late or x["started"] == round(x["unix"] - x["t"])
            ended = ended or x["e"] == "end"
    times = [x[0] if isinstance(x, list) else x["t"] for x in found]
    assert times == sorted(times)
    for x in named(found, "detail"):
        assert len(x["temp"]) == len(x["duty"])


def test_a_closed_record_can_be_dated_later() -> None:
    closed = lines("0003")
    late = {"t": 700.4, "e": "clock", "unix": 1798973800.4, "src": "browser", "started": 1798973100}
    check_lines([*closed, late])
    undated = {k: v for k, v in late.items() if k != "started"}
    wrong: list[list[Any]] = [[*closed, undated], [*closed[:-1], late, closed[-1]]]
    for found in [*wrong, [*closed, {**late, "started": True}]]:
        with pytest.raises(AssertionError):
            check_lines(found)


@each_record
def test_setpoint_waits_for_the_kiln(name: str) -> None:
    """A sample's setpoint is the one at t and its temperature an average, so it lags a little"""
    found = lines(name)
    holdback = found[0]["info"]["limits"]["holdback_c"]
    for x in found:
        if isinstance(x, list):
            if x[1] is not None and x[2] is not None:
                assert abs(x[2] - x[1]) <= holdback + 2, x
        elif None not in (x.get("setpoint_c"), x.get("temp_c")):
            assert abs(x["setpoint_c"] - x["temp_c"]) <= holdback + 0.01, x


def test_detail_agrees_with_the_samples() -> None:
    compared = nulls = 0
    for name in EXPECTED:
        found = lines(name)
        samples = {x[0]: x for x in found if isinstance(x, list)}
        for detail in named(found, "detail"):
            first = detail["t"] - len(detail["temp"]) + 1
            pairs = zip(detail["temp"], detail["duty"], strict=True)
            second = dict(enumerate(pairs, first))
            for t, sample in samples.items():
                window = [second[x] for x in range(t - 9, t + 1) if x in second]
                good = [temp for temp, _ in window if temp is not None]
                if len(window) == 10:
                    compared += 1
                    nulls += 10 - len(good)
                    assert (sample[1] is None) == (not good)
                    assert not good or sample[1] == pytest.approx(sum(good) / len(good), abs=0.006)
                    assert sample[3] == pytest.approx(sum(d for _, d in window) / 10, abs=0.006)
    assert compared >= 5 and nulls


def test_records_cover_every_kind_of_line() -> None:
    found = [x for name in EXPECTED for x in lines(name)]
    assert {x["e"] for x in found if isinstance(x, dict)} >= set(s.RECORD_LINES) | {"adjusted"}
    assert any(isinstance(x, list) and x[1] is None for x in found)
    assert {x["ended_by"] for x in named(found, "restarted")} == {None, "power_or_crash"}


def outcome(found: list[Any]) -> str | None:
    for x in named(found, "heating_done", "aborted", "faulted", "restarted"):
        if x["e"] == "aborted":
            return "interrupted" if x["reason"] in s.RESTART_REASONS else "aborted"
        return {"heating_done": "finished", "faulted": "fault", "restarted": "interrupted"}[x["e"]]
    if any(x["why"] in ("restart", "superseded") for x in named(found, "end")):
        return "interrupted"
    return None


@pytest.mark.parametrize(
    ("last", "expected"),
    [
        ([], None),
        ([{"e": "end", "why": "restart"}], "interrupted"),
        ([{"e": "end", "why": "superseded"}], "interrupted"),
        ([{"e": "aborted", "reason": "klipper_shutdown"}], "interrupted"),
        ([{"e": "aborted", "reason": "web"}, {"e": "end", "why": "superseded"}], "aborted"),
        ([{"e": "heating_done"}, {"e": "end", "why": "restart"}], "finished"),
        ([{"e": "faulted"}, {"e": "restarted"}, {"e": "end", "why": "restart"}], "fault"),
    ],
)
def test_outcome(last: list[Any], expected: str | None) -> None:
    assert outcome([{"e": "begin"}, [0, 21.4, 21.4, 0.0, 21.0], *last]) == expected


def test_a_cold_restart_closes_the_record_as_interrupted() -> None:
    found = lines("0003")
    assert not named(found, "heating_done", "aborted", "faulted", "restarted")
    assert found[-1]["why"] == "restart" and outcome(found) == "interrupted"


@each_record
def test_record_reads_as_expected(name: str) -> None:
    """The reading rules in the contract, spelled out once"""
    found, expected = lines(name), EXPECTED[name]
    sessions: list[dict[str, Any]] = []
    samples: list[tuple[int, list[Any]]] = []
    for x in found:
        if isinstance(x, list):
            samples.append((len(sessions) - 1, x))
        elif x["e"] in ("begin", "restarted"):
            sessions.append({"boot": x["boot"], "src": None, "offset": 0.0, "shift": 0.0})
        elif x["e"] == "clock":
            here = sessions[-1]
            if here["src"] is None or s.CLOCK_RANK[x["src"]] >= s.CLOCK_RANK[here["src"]]:
                here.update(src=x["src"], offset=x["unix"] - x["t"])
    for before, after in itertools.pairwise(sessions):
        after["shift"] = before["shift"]
        if after["boot"] != before["boot"] and "unset" not in (before["src"], after["src"]):
            after["shift"] = max(0.0, after["offset"] - before["offset"] + before["shift"])
    times = [x[0] + sessions[i]["shift"] for i, x in samples]
    step = found[0]["sample_s"]
    dated = next((x for x in sessions if x["src"] != "unset"), sessions[0])
    adjusted = named(found, "adjusted")

    assert len(samples) == expected["samples"]
    assert times[-1] == expected["last_t"]
    assert [x["shift"] for x in sessions] == expected["shifts"]
    gaps = [[a, b] for a, b in itertools.pairwise(times) if b - a > 3 * step]
    assert gaps == expected["gaps"]
    assert (dated["offset"], dated["src"]) == (expected["started"], expected["clock"])
    assert outcome(found) == expected["outcome"]
    plan = adjusted[-1]["plan"] if adjusted else found[0]["program"]["segments"]
    assert plan == expected["plan_as_fired"]


def test_exactly_30_seconds_is_not_a_gap() -> None:
    times = [x[0] for x in lines("0001") if isinstance(x, list)]
    assert 30 in {b - a for a, b in itertools.pairwise(times)}


@each_record
def test_record_summary(name: str) -> None:
    found = lines(name)
    ends = named(found, "end")
    assert bool(ends) == (EXPECTED[name]["outcome"] is not None)
    if ends:
        end, summary = ends[0], ends[0]["summary"]
        rows = [x for x in found if isinstance(x, list)]
        hottest = max((r for r in rows if r[1] is not None), key=lambda r: r[1])
        assert (summary["peak"], summary["peak_t"]) == (round(hottest[1], 1), hottest[0])
        assert summary["outcome"] == EXPECTED[name]["outcome"]
        assert summary["total_s"] == rows[-1][0] >= summary["heating_s"]
        ending = named(found, "heating_done", "aborted", "faulted")
        stop = named(found, "restarted", "end")[0]["t"]
        last = max(r[0] for r in rows if r[0] <= stop)
        assert summary["heating_s"] == (round(ending[0]["t"]) if ending else last)
        assert summary["on_s"] == round(sum(r[3] * 10 for r in rows))
        assert (end["started"], end["src"]) == (EXPECTED[name]["started"], EXPECTED[name]["clock"])
        assert end["why"] != "cool" or rows[-1][1] < 60


def test_notes_and_index() -> None:
    notes = load("records/0001.notes.json")
    assert s.mismatches(notes, s.NOTES) == []
    index = load("records/index.json")
    assert index["v"] == 1
    assert [e["id"] for e in index["records"]] == sorted(map(int, EXPECTED), reverse=True)
    for entry in index["records"]:
        assert s.mismatches(entry, s.INDEX_ENTRY) == []
        name = f"{entry['id']:04d}"
        found = lines(name)
        ends = named(found, "end")
        program = found[0]["program"]
        summary = ends[0]["summary"] if ends else dict.fromkeys(s.SUMMARY) | {"outcome": "open"}
        own = notes if name == "0001" else {"title": "", "cones": [], "exclude": False}
        assert entry == {
            "id": entry["id"],
            "program": program["id"],
            "name": program["name"],
            "cone": program["cone"],
            "continues": found[0]["continues"],
            "started": EXPECTED[name]["started"],
            "clock": EXPECTED[name]["clock"],
            **summary,
            **{k: own[k] for k in ("title", "cones", "exclude")},
        }
