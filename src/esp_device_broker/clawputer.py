"""Single Clawputer QuickJS transaction. Never expose a host command or raw port."""

import base64
import hashlib
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .device_observation import DeviceLogCollector, DeviceObservation

if TYPE_CHECKING:
    from .serial_backend import SerialPort


class Sources:
    """Bounded, volatile plan inputs, indexed by the exact bytes approved."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.entries: dict[str, tuple[float, bytes]] = {}

    def stage(self, code: str) -> str:
        raw = code.encode()
        if not raw.strip() or b"\0" in raw or len(raw) > 512:
            raise ValueError("invalid_js")
        digest = hashlib.sha256(raw).hexdigest()
        now = self.clock()
        self.entries = {k: v for k, v in self.entries.items() if v[0] > now}
        if digest not in self.entries and len(self.entries) >= 128:
            raise ValueError("js_capacity")
        self.entries[digest] = (now + 300, raw)
        return digest

    def resolve(self, digest: str) -> bytes:
        until, raw = self.entries.get(digest, (0, b""))
        if self.clock() >= until or not raw or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("js_source_expired")
        return raw


def exchange(
    port: "SerialPort", clock: Callable[[], float], source: bytes, live: Callable[[], bool]
) -> DeviceObservation:
    from .serial_backend import SerialFailure

    deadline = clock() + 5
    remaining = 16384

    def send(command: bytes) -> None:
        if clock() >= deadline or not live():
            raise SerialFailure("operation_interrupted_review_required")
        if port.write(command) != len(command):
            raise SerialFailure("incomplete_serial_write", step="command")

    def reply(tag: str) -> dict[str, Any]:
        nonlocal remaining
        pending = bytearray()
        while clock() < deadline and remaining:
            chunk = port.read(min(remaining, 1024))
            remaining -= len(chunk)
            if remaining < 0 or clock() >= deadline:
                break
            pending.extend(chunk)
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                if not line.startswith(b"CPJSON:"):
                    continue
                record = json.loads(line[7:].decode("utf8"))
                if isinstance(record, dict) and record.get("tag") == tag:
                    return record
        raise SerialFailure("serial_deadline", step="command")

    port.reset_input_buffer()
    send(b"\nDISPLAY_STATE\n")
    info = reply("DISPLAY_STATE")
    if not isinstance(info.get("version"), str) or not info["version"]:
        raise SerialFailure("wrong_app_identity")
    send(b"EVAL_B64 " + base64.b64encode(source) + b"\n")
    result = reply("EVAL_B64")
    if type(result.get("ok")) is not bool or not isinstance(result.get("output"), str):
        raise SerialFailure("serial_operation_uncertain")
    collector = DeviceLogCollector()
    collector.feed(b"ok=true\n" if result["ok"] else b"ok=false\n")
    for name in ("output", "stdout"):
        value = result.get(name)
        if isinstance(value, str) and value:
            collector.feed(f"{name}: {value}\n".encode())
    return collector.finish()
