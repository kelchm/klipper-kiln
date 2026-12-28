"""Run python -m tests.web.mock_server, then open /kiln/?state=ramp.

GET /mock?state=hold or /mock?mode=timeout changes all clients. Other modes
are disconnect, stale, conflict and normal. Changes live only in memory.
This is a fixture viewer and command double, not a thermal simulator.
"""

import base64
import hashlib
import itertools
import json
import mimetypes
import select
import struct
import threading
import time
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tests.contract import shapes

Data = dict[str, Any]
ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/contract"
STATES = {p.stem: json.loads(p.read_text())["result"] for p in (FIXTURES / "status").glob("*.json")}


def complete(program: Data) -> Data:
    return (
        shapes.PROGRAM_DEFAULTS
        | program
        | {"segments": [shapes.SEGMENT_DEFAULTS | step for step in program["segments"]]}
    )


def digest(program: Data) -> str:
    raw = json.dumps(program, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def describe(p: Data) -> Data:
    previous, seconds = 20.0, 0.0
    for step in p["segments"]:
        seconds += 3600 * abs(step["target_c"] - previous) / (step["rate_c_per_h"] or 200)
        seconds += step["hold_s"]
        previous = step["target_c"]
    return {k: p[k] for k in ("id", "name", "cone", "rev")} | {
        "digest": digest(p),
        "nominal_s": round(seconds),
        "segments": len(p["segments"]),
        "peak_c": max(s["target_c"] for s in p["segments"]),
    }


def error(code: str, text: str, *problems: str) -> Data:
    return {"ok": False, "error": {"code": code, "text": text, "problems": list(problems)}}


CONFLICT = error("conflict", "Changed somewhere else since you opened it")
BAD = error("bad_request", "Check the command arguments")


class Demo:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.library = {
            p.stem: complete(json.loads(p.read_text()))
            for p in (FIXTURES / "programs/valid").glob("*.json")
        }
        self.deleted: dict[str, int] = {}
        self.files = {p.name: p.read_bytes() for p in (FIXTURES / "records").iterdir()}
        self.records: list[Data] = json.loads(self.files["index.json"])["records"]
        self.calls: list[Data] = []
        self.last_id = 42
        self.mode = "normal"
        self.scene("ramp")

    def scene(self, name: str) -> None:
        snapshot = deepcopy(STATES[name])
        self.k: Data = snapshot["status"]["kiln"]
        self.delay = snapshot["eventtime"] - self.k["tick_mono_s"]
        self.mode = "normal"
        # The status examples reference firing 42, outside the four log fixtures.
        # Interpolate its example events to give the preview a synthetic trace.
        k = self.k
        if k["record"]["id"] == 42 and k["plan"]:
            points = [(e["elapsed_s"], e["temp_c"]) for e in k["events"] if e["temp_c"] is not None]
            points.append((k["elapsed_s"], k["temp_c"]))
            rows = [json.dumps({"e": "begin", "id": 42, "t": 0, "sample_s": 10})]
            for (a, lo), (b, hi) in itertools.pairwise(points):
                for t in range(a, b, 10):
                    rows.append(json.dumps([t, lo + (hi - lo) * (t - a) / (b - a), None, 0, None]))
            self.files["0042.jsonl"] = "\n".join(rows).encode()

    def snapshot(self) -> Data:
        now = time.monotonic()
        delay = 8 if self.mode == "stale" else self.delay
        self.k["tick_mono_s"] = int(now) - delay
        kiln = deepcopy(self.k)
        if self.mode == "recording":
            kiln["record"]["id"] = self.records[0]["id"]
        return {
            "eventtime": now,
            "status": {
                "kiln": kiln,
                "webhooks": {"state": "ready", "state_message": ""},
            },
        }

    def rpc(self, request: Data) -> Data:
        method = request["method"]
        if method == "server.connection.identify":
            return {"connection_id": 1}
        if method == "server.info":
            return {"klippy_state": "ready"}
        if method == "printer.objects.subscribe":
            return self.snapshot()
        name = method.removeprefix("printer.kiln.")
        args = request.get("params", {})
        self.calls.append(request)
        result: Data
        if name == "programs":
            result = {
                "programs": [describe(p) for p in self.library.values()],
                "bad": [{"id": "broken", "problems": ["Longer than 72 hours"]}],
            }
        elif name == "program_get":
            p = self.library.get(args["id"])
            result = (
                {"program": p, "digest": digest(p)} if p else error("not_found", "No such program")
            )
        elif name == "set_clock":
            result = {"clock": "browser"} if 1.7e9 <= args["unix"] <= 4.1e9 else BAD
        elif name != "abort" and self.mode == "conflict":
            result = CONFLICT
        elif name.startswith("program_"):
            result = self.program(name, args)
        elif name.startswith("record_"):
            result = self.record(name, args)
        else:
            result = self.fire(name, args)
        return {"ok": True, "error": None, "change": self.k["change"]} | result

    def program(self, name: str, args: Data) -> Data:
        p = args.get("program", args)
        key = p["id"]
        current = self.library.get(key)
        if p["rev"] != (current or {}).get("rev", 0):
            return CONFLICT
        if name == "program_delete":
            if not current:
                return error("not_found", "No such program")
            self.deleted[key] = self.library.pop(key)["rev"]
            return {}
        saved = complete(p)
        problems = shapes.mismatches(saved, shapes.PROGRAM)
        if not problems and describe(saved)["nominal_s"] > 259200:
            problems.append("Longer than 72 hours")
        if problems:
            return error("invalid", "This program has problems", *problems)
        saved["rev"] = (p["rev"] or self.deleted.get(key, 0)) + 1
        self.library[key] = saved
        return {"program": saved}

    def record(self, name: str, args: Data) -> Data:
        key = args["id"]
        entry = next((r for r in self.records if r["id"] == key), None)
        if not entry:
            return error("not_found", f"No firing {key}")
        path = f"{key:04}.notes.json"
        if name == "record_delete":
            if entry["outcome"] == "open":
                return error("refused", "Still recording")
            self.records.remove(entry)
            self.files.pop(path, None)
            self.files.pop(f"{key:04}.jsonl", None)
            return {}
        notes = {k: v for k, v in args.items() if k != "id"}
        if shapes.mismatches(notes, shapes.NOTES):
            return BAD
        if notes["rev"] != json.loads(self.files.get(path, b"{}")).get("rev", 0):
            return CONFLICT
        notes["rev"] += 1
        self.files[path] = json.dumps(notes).encode()
        entry.update({k: notes[k] for k in ("title", "cones", "exclude")})
        if notes["started"] is not None:
            entry.update(started=notes["started"], clock="owner")
        return {"rev": notes["rev"]}

    def begin(self, p: Data, n: int) -> None:
        k = self.k
        self.last_id += 1
        k.update(
            program=p["id"],
            name=p["name"],
            cone=p["cone"],
            rev=p["rev"],
            plan=deepcopy(p["segments"]),
            start_segment=n,
            segment=n,
            start_c=k["temp_c"],
            segment_start_c=k["temp_c"],
            elapsed_s=0,
            peak_c=k["temp_c"],
            changed=False,
            short=[],
            paused=False,
            waiting=False,
            outcome=None,
            ended_by=None,
            interrupted=None,
            state="ramp",
            setpoint_c=k["temp_c"],
            cool_to_c=p["cool_to_c"] or 100,
            contactor=True,
            events=[],
            levelled_off_c=None,
        )
        k["record"]["id"] = self.last_id
        unix = round(time.time())
        self.records.insert(
            0,
            dict(
                id=self.last_id,
                program=p["id"],
                name=p["name"],
                cone=p["cone"],
                outcome="open",
                started=unix,
                clock="browser",
                title="",
                cones=[],
                exclude=False,
                continues=None,
                peak=None,
                peak_t=None,
                total_s=None,
                heating_s=None,
                on_s=None,
            ),
        )
        head = dict(
            e="begin",
            id=self.last_id,
            t=0,
            program=p,
            start_segment=n,
            unix=unix,
            clock_src="browser",
            sample_s=10,
        )
        self.files[f"{self.last_id:04}.jsonl"] = (
            json.dumps(head)
            + "\n"
            + json.dumps([0, k["temp_c"], k["temp_c"], 0, k["heatsink_c"]])
            + "\n"
        ).encode()

    def fire(self, name: str, args: Data) -> Data:
        k = self.k
        old = None
        if name == "abort":
            if name not in k["actions"]:
                return {}
        elif args.get("expect_change", k["change"]) != k["change"]:
            return error("stale", "The kiln has changed since this was shown, so nothing was done")
        elif name not in k["actions"]:
            return error("refused", "Action unavailable")
        if name == "save_changes":
            p = self.library.get(k["program"])
            if not p or p["rev"] != k["rev"]:
                return CONFLICT
            p.update(segments=deepcopy(k["plan"]), rev=p["rev"] + 1)
            k.update(rev=p["rev"], changed=False)
            k["actions"].remove(name)
            return {"rev": p["rev"]}
        if name == "start":
            program = self.library.get(args["program"])
            if not program:
                return error("not_found", "No such program")
            if args.get("rev", program["rev"]) != program["rev"] or args.get(
                "digest", digest(program)
            ) != digest(program):
                return CONFLICT
            n = args.get("segment", 1)
            if not 1 <= n <= len(program["segments"]):
                return error("refused", "No such segment")
            self.begin(program, n)
        elif name == "manual":
            hold = args.get("hold_s", k["limits"]["manual_hold_s"])
            if not 20 <= args["target_c"] <= 1230 or not 1 <= hold <= 86400:
                return BAD
            self.begin(
                complete(
                    dict(
                        id=None,
                        name="Manual",
                        rev=None,
                        format=1,
                        segments=[dict(target_c=args["target_c"], rate_c_per_h=None, hold_s=hold)],
                    )
                ),
                1,
            )
        elif name == "abort" or (name == "skip" and k["segment"] == len(k["plan"])):
            k.update(
                state="cooling",
                outcome="aborted" if name == "abort" else "finished",
                ended_by="web" if name == "abort" else None,
                paused=False,
                waiting=False,
                setpoint_c=None,
                duty=0,
                contactor=False,
                target_range_c=None,
                hold_left_s=0,
            )
        elif name == "acknowledge":
            k["interrupted"] = None
            if k["state"] == "complete":
                k["state"] = "idle"
        elif name == "clear_fault":
            k.update(state="idle", fault=None)
        elif name == "skip":
            k.update(
                segment=k["segment"] + 1,
                state="ramp",
                segment_start_c=k["temp_c"],
                levelled_off_c=None,
                waiting=False,
            )
        elif name in ("pause", "resume"):
            k.update(paused=name == "pause", pause_left_s=7200 if name == "pause" else 0)
        elif name in ("adjust_hold", "adjust_target"):
            step = k["plan"][k["segment"] - 1]
            old = step["hold_s" if name == "adjust_hold" else "target_c"]
            if name == "adjust_hold":
                value = min(86400, max(0, step["hold_s"] + args["delta_s"]))
                k["hold_left_s"] = max(0, k["hold_left_s"] + value - step["hold_s"])
                step["hold_s"] = value
            else:
                value = round(step["target_c"] + args["delta_c"], 2)
                low, high = k["target_range_c"]
                if not low <= value <= high:
                    return error("refused", "Target outside allowed range")
                step["target_c"] = value
            k["changed"] = True
        k["change"] += 2 if name in ("start", "manual", "skip") else 1
        if k["state"] in shapes.HEATING:
            k["actions"] = [
                "abort",
                "skip",
                "adjust_hold",
                "adjust_target",
                "resume" if k["paused"] else "pause",
            ]
            if name in ("start", "manual", "skip"):
                step = k["plan"][k["segment"] - 1]
                target = step["target_c"]
                k["hold_left_s"] = step["hold_s"]
                k["cooling_ramp"] = target < k["segment_start_c"]
                k["target_range_c"] = (
                    [max(20, target - 50), min(1230, target + 50)] if k["program"] else [20, 1230]
                )
        else:
            k["actions"] = ["start", "manual"] if k["sensor"]["valid"] else []
            if k["interrupted"]:
                k["actions"].append("acknowledge")
        if k["changed"] and k["program"]:
            k["actions"].append("save_changes")
        self.event(name, old)
        return {}

    def event(self, name: str, old: float | None) -> None:
        k = self.k
        key = k["record"]["id"]
        if not key or key <= 42:
            return
        event = {
            "t": k["elapsed_s"],
            "segment": k["segment"],
            "e": {
                "start": "started",
                "manual": "started",
                "abort": "aborted",
                "pause": "paused",
                "resume": "resumed",
                "skip": "skipped",
            }.get(name, name),
        }
        if name.startswith("adjust_"):
            event.update(
                e="adjusted",
                old=old,
                plan=k["plan"],
                what="hold_s" if name == "adjust_hold" else "target_c",
                new=k["plan"][k["segment"] - 1]["hold_s" if name == "adjust_hold" else "target_c"],
            )
        if name == "abort":
            event.update(reason="web")
        self.files[f"{key:04}.jsonl"] += (json.dumps(event) + "\n").encode()
        if k["outcome"]:
            self.records[0].update(
                outcome=k["outcome"],
                peak=k["peak_c"],
                heating_s=k["elapsed_s"],
                total_s=k["elapsed_s"],
            )
            k["record"]["id"] = None


class Server(ThreadingHTTPServer):
    def __init__(self, port: int = 0):
        super().__init__(("127.0.0.1", port), Handler)
        self.demo = Demo()


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    rbufsize = 0

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        demo = self.server.demo
        if url.path == "/websocket":
            self.websocket()
            return
        data: bytes | None = None
        path = url.path
        with demo.lock:
            query = parse_qs(url.query)
            if path in ("/mock", "/kiln/"):
                if "state" in query:
                    state = query["state"][0]
                    if state not in STATES:
                        self.send_error(400)
                        return
                    demo.scene(state)
                if "mode" in query:
                    demo.mode = query["mode"][0]
            if path == "/mock":
                data = json.dumps(demo.snapshot()).encode()
            if path == "/kiln/":
                path += "index.html"
            if path.startswith("/kiln/records/"):
                file = path.removeprefix("/kiln/records/")
                if file == "index.json":
                    records = demo.records
                    if demo.mode == "closed":
                        records = [dict(records[0], outcome="finished", peak=93.33), *records[1:]]
                    data = json.dumps({"v": 1, "records": records}).encode()
                else:
                    data = demo.files.get(file)
            elif path.startswith("/kiln/") and path.count("/") == 2:
                asset = ROOT / "web" / path.removeprefix("/kiln/")
                if asset.is_file():
                    data = asset.read_bytes()
        if data is None and not path.endswith(".notes.json"):
            self.send_error(404)
            return
        self.send_response(200 if data else 204)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/json")
        if data:
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def read_exact(self, size: int) -> bytes:
        buf = bytearray()
        while len(buf) < size:
            block = self.rfile.read(size - len(buf))
            if not block:
                raise EOFError
            buf.extend(block)
        return bytes(buf)

    def frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        size = (
            bytes([n])
            if n < 126
            else (struct.pack("!BH", 126, n) if n <= 65535 else struct.pack("!BQ", 127, n))
        )
        self.wfile.write(bytes([128 | opcode]) + size + payload)

    def receive(self) -> Data:
        message = bytearray()
        while True:
            first, size = self.read_exact(2)
            opcode = first & 15
            if not size & 128:
                raise EOFError
            n = size & 127
            if n >= 126:
                n = int.from_bytes(self.read_exact(2 if n == 126 else 8))
            if n + len(message) > 1_000_000:
                raise EOFError
            mask = self.read_exact(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self.read_exact(n)))
            if opcode == 8:
                self.frame(8, payload)
                raise EOFError
            if opcode == 9:
                self.frame(10, payload)
            if opcode in (0, 1):
                message.extend(payload)
                if first & 128:
                    request: Data = json.loads(message)
                    return request

    def websocket(self) -> None:
        self.close_connection = True
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400)
            return
        sha = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode())
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(sha.digest()).decode())
        self.end_headers()
        demo = self.server.demo
        previous: Data | None = None
        try:
            while demo.mode != "disconnect":
                if select.select([self.connection], [], [], 0.12)[0]:
                    req = self.receive()
                    with demo.lock:
                        result = demo.rpc(req)
                        if req["method"] == "printer.objects.subscribe":
                            previous = result["status"]["kiln"]
                        if (
                            demo.mode == "timeout"
                            and req["method"].startswith("printer.kiln.")
                            and req["method"]
                            not in (
                                "printer.kiln.programs",
                                "printer.kiln.program_get",
                                "printer.kiln.set_clock",
                            )
                        ):
                            continue
                        reply = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result})
                    self.frame(1, reply.encode())
                if previous is not None:
                    with demo.lock:
                        current = demo.snapshot()
                    k = current["status"]["kiln"]
                    delta = {field: v for field, v in k.items() if previous[field] != v}
                    if delta:
                        self.frame(
                            1,
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "notify_status_update",
                                    "params": [{"kiln": delta}, current["eventtime"]],
                                }
                            ).encode(),
                        )
                    previous = k
        except (OSError, EOFError):
            pass


if __name__ == "__main__":
    with Server(8765) as server:
        print("Mock kiln at http://127.0.0.1:8765/kiln/?state=ramp", flush=True)
        server.serve_forever()
