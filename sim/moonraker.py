"""The little of Moonraker that the web page uses: JSON-RPC over a WebSocket, passed on to klippy's
API socket. The page and the module can't tell it from the real one.

Moonraker and the page both live in real time, but the kiln may run at 100 times that. So the two
times the page compares, `eventtime` and `tick_mono_s`, are turned into real time on the way.
"""

import base64
import hashlib
import json
import select
import socket
import struct
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

Data = dict[str, Any]
METHODS = {
    "printer.info": "info",
    "printer.objects.list": "objects/list",
    "printer.objects.query": "objects/query",
    "printer.objects.subscribe": "objects/subscribe",
    "printer.gcode.script": "gcode/script",
    "printer.emergency_stop": "emergency_stop",
    "printer.restart": "gcode/restart",
    "printer.firmware_restart": "gcode/firmware_restart",
}
LOOK_S = 0.25  # how often klippy is asked how it is
SHUTDOWN = "klippy_shutdown"


class Gone(Exception):
    """The other end closed the connection"""


class Klippy:
    """A connection to klippy's API socket"""

    def __init__(self, path: str) -> None:
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(5)
        self.received = b""
        try:
            self.socket.connect(path)
        except OSError as e:
            self.socket.close()
            raise Gone from e

    def send(self, message: Data) -> None:
        try:
            self.socket.sendall(json.dumps(message).encode() + b"\x03")
        except OSError as e:
            raise Gone from e

    def receive(self) -> list[Data]:
        try:
            block = self.socket.recv(65536)
        except OSError as e:
            raise Gone from e
        if not block:
            raise Gone
        *whole, self.received = (self.received + block).split(b"\x03")
        return [json.loads(raw) for raw in whole]

    def call(self, method: str, **params: Any) -> Data:
        """One request on a connection that is used for nothing else"""
        self.send({"id": 1, "method": method, "params": params})
        while True:
            for message in self.receive():
                if message.get("id") == 1:
                    return message

    def close(self) -> None:
        self.socket.close()


def tell_of_shutdown(printer: Any) -> None:
    """At 100 times real speed klippy has restarted before anyone asks how it is. So it says it, on
    the connections it has, in order with everything else"""

    def tell() -> None:
        for client in list(printer.lookup_object("webhooks").sconn.clients.values()):
            client.send({"method": SHUTDOWN})

    printer.register_event_handler("klippy:shutdown", tell)


class WebSocket:
    """The server's end of one WebSocket, after the browser asked for it"""

    def __init__(self, connection: socket.socket) -> None:
        self.socket = connection

    @staticmethod
    def accept(key: str) -> str:
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        return base64.b64encode(digest).decode()

    def _read(self, size: int) -> bytes:
        found = b""
        while len(found) < size:
            try:
                block = self.socket.recv(size - len(found))
            except OSError as e:
                raise Gone from e
            if not block:
                raise Gone
            found += block
        return found

    def _write(self, kind: int, payload: bytes) -> None:
        size = len(payload)
        if size < 126:
            head = struct.pack("!BB", 0x80 | kind, size)
        elif size < 65536:
            head = struct.pack("!BBH", 0x80 | kind, 126, size)
        else:
            head = struct.pack("!BBQ", 0x80 | kind, 127, size)
        try:
            self.socket.sendall(head + payload)
        except OSError as e:
            raise Gone from e

    def send(self, message: Data) -> None:
        self._write(1, json.dumps({"jsonrpc": "2.0", **message}).encode())

    def receive(self) -> Data | None:
        """None if it was only a ping"""
        message = b""
        while True:
            first, size = self._read(2)
            if not size & 0x80:
                raise Gone  # a browser always masks
            size &= 0x7F
            if size >= 126:
                size = int.from_bytes(self._read(2 if size == 126 else 8))
            if size + len(message) > 1_000_000:
                raise Gone
            mask = self._read(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(size)))
            kind = first & 0x0F
            if kind == 8:
                self._write(8, payload)
                raise Gone
            if kind == 9:
                self._write(10, payload)
                return None
            if kind in (0, 1):
                message += payload
                if first & 0x80:
                    request: Data = json.loads(message)
                    return request


class Bridge:
    """One browser. Runs in a thread of its own."""

    def __init__(self, browser: WebSocket, path: str, real_time: Callable[[float], float]) -> None:
        self.browser, self.path, self.real_time = browser, path, real_time
        self.klippy: Klippy | None = None
        self.state = "disconnected"
        self.next_look = 0.0
        self.serial = 0
        self.waiting: dict[int, Any] = {}  # our number: the browser's

    def run(self) -> None:
        try:
            while True:
                self._look()
                files = [self.browser.socket, *([self.klippy.socket] if self.klippy else [])]
                ready = select.select(files, [], [], LOOK_S / 2)[0]
                if self.browser.socket in ready and (request := self.browser.receive()):
                    self._request(request)
                if self.klippy and self.klippy.socket in ready:
                    self._from_klippy()
        except (Gone, ValueError):
            pass
        finally:
            if self.klippy:
                self.klippy.close()

    def _look(self) -> None:
        if time.monotonic() < self.next_look:
            return
        self.next_look = time.monotonic() + LOOK_S
        try:
            self.klippy = self.klippy or Klippy(self.path)
        except Gone:
            self._lost()
            return
        with suppress(Gone):  # what it said before it went is still to be read, and then its end
            self.klippy.send({"id": 0, "method": "info", "params": {}})

    def _lost(self) -> None:
        if self.klippy:
            self.klippy.close()
        self.klippy = None
        for id in self.waiting.values():
            self._refuse(id, 503, "Klippy Disconnected")
        self.waiting.clear()
        self._now("disconnected")

    def _now(self, state: str) -> None:
        if state != self.state:
            self.state = state
            if state in ("ready", "shutdown", "disconnected"):
                self.browser.send({"method": f"notify_klippy_{state}"})

    def _refuse(self, id: Any, code: int, text: str) -> None:
        self.browser.send({"id": id, "error": {"code": code, "message": text}})

    def _request(self, request: Data) -> None:
        id, method, params = request.get("id"), request.get("method", ""), request.get("params")
        if method == "server.connection.identify":
            self.browser.send({"id": id, "result": {"connection_id": 1}})
            return
        if method == "server.info":
            connected = self.klippy is not None
            state = {"klippy_connected": connected, "klippy_state": self.state}
            self.browser.send({"id": id, "result": state})
            return
        ours = METHODS.get(method)
        if method.startswith("printer.kiln."):
            ours = "kiln/" + method.removeprefix("printer.kiln.")
        if ours is None:
            self._refuse(id, -32601, "Method not found")
            return
        params = dict(params or {})
        if ours == "objects/subscribe":
            params["response_template"] = {"method": "process_status_update"}
        self.serial += 1
        try:
            if self.klippy is None:
                raise Gone
            self.klippy.send({"id": self.serial, "method": ours, "params": params})
            self.waiting[self.serial] = id
        except Gone:
            self._refuse(id, 503, "Klippy Host not connected")

    def _from_klippy(self) -> None:
        assert self.klippy
        try:
            messages = self.klippy.receive()
        except Gone:
            self._lost()
            return
        for message in messages:
            if message.get("method") == "process_status_update":
                found = self._in_real_time(message["params"])
                update = [found["status"], found["eventtime"]]
                self.browser.send({"method": "notify_status_update", "params": update})
            elif message.get("method") == SHUTDOWN:
                self._now("shutdown")
            elif message.get("id") == 0:
                self._now(message["result"]["state"])
            elif message.get("id") in self.waiting:
                id = self.waiting.pop(message["id"])
                if "error" in message:
                    self._refuse(id, 400, message["error"]["message"])
                else:
                    result = message["result"]
                    if "eventtime" in result:
                        result = self._in_real_time(result)
                    self.browser.send({"id": id, "result": result})

    def _in_real_time(self, found: Data) -> Data:
        kiln = found["status"].get("kiln")
        if kiln and "tick_mono_s" in kiln:
            kiln["tick_mono_s"] = self.real_time(kiln["tick_mono_s"])
        return {**found, "eventtime": self.real_time(found["eventtime"])}
