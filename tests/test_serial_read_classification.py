"""Synthetic read errors identify a boundary, never a guessed root cause."""

import json
import threading

import pytest
import serial
from test_serial_backend import Clock, FakePort, backend

from esp_device_broker.models import TestName as Action
from esp_device_broker.serial_backend import Reader, SerialFailure
from esp_device_broker.smoke_port import SmokePort


@pytest.mark.parametrize(
    "error,code,origin",
    [
        (OSError, "serial_read_failed", "port_read_os_error"),
        (serial.SerialException, "serial_read_failed", "port_read_os_error"),
        (RuntimeError, "serial_operation_uncertain", "port_read_error"),
    ],
)
async def test_read_errors_are_fixed_safe_and_close_without_retry(error, code, origin):
    device, port = backend()

    def fail(size):
        raise error("SYNTHETIC_PRIVATE_DRIVER_ERROR token=SYNTHETIC_SECRET")

    port.read = fail
    plan = {"test": Action.HELLO.value, **device.prepare(Action.HELLO)}
    with pytest.raises(SerialFailure) as caught:
        await device.execute(plan, lambda _: None)
    assert caught.value.code == code
    assert caught.value.diagnostic["failure_origin"] == origin
    assert "SYNTHETIC_PRIVATE" not in json.dumps(caught.value.diagnostic)
    assert "SYNTHETIC_SECRET" not in str(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert port.opens == port.closes == 1 and port.writes == []
    assert device.active == 0 and not device.hardware_connected and not device.ownership_uncertain


@pytest.mark.parametrize("source", ["authority", "stop", "lookup_os_error", "lookup_non_os_error"])
def test_smoke_guard_origin_does_not_guess_the_reason_or_read_the_inner_port(source):
    clock = Clock()
    inner = FakePort(clock)
    stop = threading.Event()

    def live():
        if source == "lookup_os_error":
            raise TimeoutError("SYNTHETIC_PRIVATE_AUTHORITY_ERROR")
        if source == "lookup_non_os_error":
            raise RuntimeError("SYNTHETIC_PRIVATE_AUTHORITY_ERROR")
        return source != "authority"

    if source == "stop":
        stop.set()
    reader = Reader(SmokePort(inner, live, stop), lambda _: None, clock, 10)
    with pytest.raises(SerialFailure) as caught:
        reader.read_once()
    assert caught.value.code == "operation_interrupted_review_required"
    assert caught.value.diagnostic["failure_origin"] == "authority_or_stop_check"
    assert clock.value == 0 and inner.writes == []
    assert "SYNTHETIC_PRIVATE" not in json.dumps(caught.value.diagnostic)
