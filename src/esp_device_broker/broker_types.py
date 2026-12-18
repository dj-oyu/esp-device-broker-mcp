"""Shared broker types, errors, constants, and plan digest helper."""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from .capture import CapturedImage
from .device_observation import DeviceObservation
from .lease_manager import Session as Session
from .models import MODULE_LOG_TESTS, TestName

# Longest a pre-requested job may wait for the device once its parent has finished.
DEVICE_WAIT_SECONDS = 1800.0
# A deferred job whose promotion hit a momentary source-cache conflict is retried on
# later ticks for this long; the wait never blocks the maintenance loop.
DEFERRED_BUSY_WINDOW_SECONDS = 120.0
DEFERRED_BUSY_RETRY_SECONDS = 5.0


SERIAL_PORT_OPEN_MEANING = (
    "The broker opens the serial port only while a job runs; false while idle is normal "
    "and does not mean the device is unplugged. hardware_connected is the same value."
)
USB_PRESENCE_MEANING = (
    "present: exactly one USB device matches the registered selector; missing: none; "
    "ambiguous: more than one. Enumeration only; it does not prove the firmware responds."
)

# Device jobs whose serial bytes the backend tees into the durable job log.
_NON_DEVICE_LOG_TESTS = frozenset(test.value for test in MODULE_LOG_TESTS)
_TERMINAL_LOG_STATES = frozenset({"succeeded", "failed", "needs_review", "cancelled"})


# Saved captures of removed legacy jobs stay readable (read paths only).
_CAPTURE_READ_TESTS = (TestName.CAPTURE.value, "derby_smoke")
_CATALOG_INVALIDATING_TESTS = frozenset(
    {
        TestName.FLASH.value,
        TestName.RESTORE.value,
        TestName.BACKUP.value,
        TestName.RESTART.value,
    }
)


class BrokerError(ValueError):
    """Public, fixed-string errors. Do not include exceptions or request content."""


class TransientRefusal(BrokerError):
    """A refusal caused by a momentary conflict; the public code is unchanged."""


class RecoveryPointRefusal(BrokerError):
    """A fixed recovery-point refusal code plus details the public gate re-validates."""

    def __init__(self, code: str, details: dict[str, Any] | None) -> None:
        super().__init__(code)
        self.details = details


@dataclass
class WorkSession:
    resume_token: str = field(repr=False)
    id: str
    owner: str
    principal_id: str
    scopes: frozenset[str]
    deadline: float
    state: str = "open"
    request_id: str | None = None
    # Per-device request tracking for unified multi-device sessions (device_id -> request_id).
    device_requests: dict[str, str] = field(default_factory=dict)


@dataclass
class DeviceWait:
    id: str
    session_id: str
    lease_seconds: int
    deadline: float
    state: str = "waiting"
    device_id: str = "default"
    lease_id: str | None = None
    ticket_id: str | None = None
    job_id: str | None = None
    principal_id: str | None = None
    origin: str | None = None


@dataclass(frozen=True, repr=False)
class ExecutionIntent:
    """Process-local request to run exactly one plan from an explicit authenticated request."""

    epoch: str
    plan_hash: str
    job_id: str
    lease_id: str
    principal_id: str | None
    owner: str
    work_session_id: str | None
    deadline: float
    lease_ref: Session | None = None
    work_ref: WorkSession | None = None


@dataclass(frozen=True)
class RetainedCapture:
    principal_id: str = field(repr=False)
    image: CapturedImage = field(repr=False)
    deadline: float
    origin: str
    born_utc: str
    delivery_state: str = "available"
    policy_target: str = ""


@dataclass(frozen=True, repr=False)
class RetainedDeviceObservation:
    principal_id: str
    origin: str
    observation: DeviceObservation
    deadline: float
    owner_only: bool = False


def digest_plan(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()
