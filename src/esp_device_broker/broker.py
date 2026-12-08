"""Single resident device broker composed from modular mixins (multi-device ready)."""

import asyncio
import hashlib
import os
import re
import secrets
import tempfile
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from filelock import FileLock, Timeout

from .app_sessions import AppSessions
from .backend import Backend, MockBackend
from .broker_artifacts import BrokerArtifactsMixin
from .broker_deferred import BrokerDeferredMixin
from .broker_execution import BrokerExecutionMixin
from .broker_sessions import BrokerSessionsMixin
from .broker_types import (
    _CAPTURE_READ_TESTS as _CAPTURE_READ_TESTS,
)
from .broker_types import (
    _CATALOG_INVALIDATING_TESTS as _CATALOG_INVALIDATING_TESTS,
)
from .broker_types import (
    _NON_DEVICE_LOG_TESTS as _NON_DEVICE_LOG_TESTS,
)
from .broker_types import (
    _TERMINAL_LOG_STATES as _TERMINAL_LOG_STATES,
)
from .broker_types import (
    DEFERRED_BUSY_RETRY_SECONDS as DEFERRED_BUSY_RETRY_SECONDS,
)
from .broker_types import (
    DEFERRED_BUSY_WINDOW_SECONDS as DEFERRED_BUSY_WINDOW_SECONDS,
)
from .broker_types import (
    DEVICE_WAIT_SECONDS as DEVICE_WAIT_SECONDS,
)
from .broker_types import (
    SERIAL_PORT_OPEN_MEANING as SERIAL_PORT_OPEN_MEANING,
)
from .broker_types import (
    USB_PRESENCE_MEANING as USB_PRESENCE_MEANING,
)
from .broker_types import (
    BrokerError as BrokerError,
)
from .broker_types import (
    DeviceWait as DeviceWait,
)
from .broker_types import (
    ExecutionIntent as ExecutionIntent,
)
from .broker_types import (
    RecoveryPointRefusal as RecoveryPointRefusal,
)
from .broker_types import (
    RetainedCapture as RetainedCapture,
)
from .broker_types import (
    RetainedDeviceObservation as RetainedDeviceObservation,
)
from .broker_types import (
    TransientRefusal as TransientRefusal,
)
from .broker_types import (
    WorkSession as WorkSession,
)
from .broker_types import (
    digest_plan as digest_plan,
)
from .broker_worker import BrokerWorkerMixin
from .capture_store import CaptureStore
from .config import Settings
from .continuation import (
    Deferred,
    Hold,
    Tickets,
)
from .execution_authority import ExecutionAuthority
from .flash_binding import FlashBinding
from .job_logs import JobLogStore
from .lease_manager import LeaseManager, MultiDeviceLeaseManager, ReleaseRefused
from .lease_manager import Session as Session  # re-exported: callers import it from here
from .logs import Event, LogBook
from .operator_notifications import OperatorNotifications
from .store import Store


def device_lock_path(backend: str = "mock", device_key: str | None = None) -> Path:
    # Stable across state directories, worktrees and localhost ports for this OS user.
    # Optional device_key isolates per-device locks for multi-device setups.
    if hasattr(os, "getuid"):
        identity = str(os.getuid())
    else:  # Windows: query the OS, not mutable USERNAME/HOME environment variables.
        import ctypes
        from ctypes import wintypes

        size = wintypes.DWORD(257)
        buffer = ctypes.create_unicode_buffer(size.value)
        windows_api = cast(Any, ctypes).windll
        if not windows_api.advapi32.GetUserNameW(buffer, ctypes.byref(size)):
            raise BrokerError("cannot_resolve_os_user")
        identity = buffer.value
    user_key = hashlib.sha256(identity.encode()).hexdigest()[:16]
    directory = Path(tempfile.gettempdir()) / f"esp-broker-{user_key}"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise BrokerError("unsafe_lock_directory")
    if device_key:
        suffix = hashlib.sha256(device_key.encode()).hexdigest()[:12]
        return directory / f"{backend}-{suffix}-device.lockfile"
    return directory / f"{backend}-device.lockfile"



class Broker(
    BrokerDeferredMixin,
    BrokerSessionsMixin,
    BrokerExecutionMixin,
    BrokerArtifactsMixin,
    BrokerWorkerMixin,
):
    def __init__(
        self,
        settings: Settings,
        *,
        backend: Backend | None = None,
        clock: Callable[[], float] = time.monotonic,
        lock_path: Path | None = None,
        serial_enabled: bool = False,
        principal_valid: Callable[[str, str, frozenset[str]], bool] | None = None,
        device_id: str = "default",
    ) -> None:
        self.device_id = device_id
        self.settings = settings
        if settings.backend == "serial" and not serial_enabled:
            raise BrokerError("serial_runtime_opt_in_required")
        if backend is not None:
            self.backend = backend
        elif settings.backend == "serial":
            from .serial_backend import SerialBackend

            serial_cfg = settings.serial
            if serial_cfg is None:
                effective = settings.effective_devices()
                if not effective:
                    raise BrokerError("serial_device_required")
                first_id, first_reg = next(iter(effective.items()))
                if self.device_id == "default":
                    self.device_id = first_id
                serial_cfg = first_reg.to_serial_settings()
            self.backend = SerialBackend(serial_cfg)
        else:
            self.backend = MockBackend(settings.mock_stage_seconds)
        if self.backend.name != settings.backend:
            raise BrokerError("backend_configuration_mismatch")
        self.clock = clock
        self.epoch = uuid4().hex
        # The only writer of device leases and their deadlines (jobs.md section 3).
        # `lease_pool` coordinates per-device leases under unified WorkSessions.
        self.lease_pool = MultiDeviceLeaseManager()
        self.leases: LeaseManager = self.lease_pool.register_device(
            self.device_id, lambda: self._physical_busy()
        )
        self.principal_valid = principal_valid
        # The pre-run / pre-write checks of every checkpoint (stage 3b).
        self.authority = ExecutionAuthority(self)
        # Rotation lineage (recorded, current) -> bool; None means exact principals only.
        self.principal_lineage: Callable[[str, str], bool] | None = None
        self.app_sessions = AppSessions()
        self.app_sessions.installed_elf = self._installed_elf
        self.work_sessions: dict[str, WorkSession] = {}
        self.device_requests: dict[str, DeviceWait] = {}
        self.waiters: list[str] = []
        self.hold: Hold | None = None
        self.tickets = Tickets(self._store, lambda: self.epoch)
        self.deferred = Deferred(self._store, lambda: self.epoch)
        self._deferred_busy: dict[str, tuple[float, float]] = {}  # job -> (first, not_before)
        self._queue_sequence = 0
        self.maintenance: asyncio.Task[None] | None = None
        self.active_job: str | None = None
        self.operator_changes = OperatorNotifications()
        self.logs = LogBook(settings.log_capacity, on_change=self.operator_changes.notify)
        self.job_logs = JobLogStore(settings.state_dir / "job-logs")
        self.capture_store = CaptureStore(settings.state_dir / "captures")
        self._job_log_failures: set[str] = set()
        from .firmware_build import FirmwareBuild

        self.firmware_build = FirmwareBuild(settings, settings.state_dir / "history.sqlite3")
        from .firmware_source import FirmwareSource

        self.firmware_source = FirmwareSource(settings, self._store, clock=lambda: self.clock())
        from .profile_jobs import ProfileJobs

        self.profile_jobs = ProfileJobs(self)
        from .firmware_flash import FirmwareFlash

        self.firmware_flash = FirmwareFlash(
            settings, self.backend, self.firmware_build, self._store
        )
        self.firmware_flash.same_owner = self.same_owner
        self.firmware_build.on_logs_change = self.operator_changes.notify_logs
        for module in (self.firmware_build, self.firmware_source, self.firmware_flash):
            module.open_job_log = self._open_job_log
            module.job_logs = self.job_logs
        self.firmware_source.on_logs_change = self.operator_changes.notify_logs
        self.firmware_flash.on_logs_change = self.operator_changes.notify_logs
        self.app_sessions.on_logs_change = self.operator_changes.notify_logs
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(settings.max_queue)
        self.worker: asyncio.Task[None] | None = None
        self.store: Store | None = None
        self.closing = False
        self.execution_uncertain = False
        # RAM only: the fixed reason the latch was set, for status and re-check.
        self.execution_uncertain_reason: str | None = None
        # The job the device worker is processing right now, from dequeue until its
        # final cleanup. `active_job` can stay set after an unconfirmed close.
        self._worker_job: str | None = None
        self.captures: dict[str, RetainedCapture] = {}
        self.device_observations: dict[str, RetainedDeviceObservation] = {}
        self._flash_bindings: dict[str, FlashBinding] = {}
        # One offloaded firmware verification at a time: the source-cache guard
        # refuses (never waits for) a concurrent user, as the loop once serialized.
        self._file_verification = asyncio.Lock()
        self._execution_bindings: dict[str, str] = {}
        self._execution_intents: dict[str, ExecutionIntent] = {}
        self._device_lock = FileLock(
            str(lock_path or device_lock_path(settings.backend)), timeout=0
        )
        self._state_lock = FileLock(str(settings.state_dir / "broker.lockfile"), timeout=0)
        from .home_recovery import HomeRecovery

        self.home_recovery = HomeRecovery(self)

    def same_owner(self, recorded: object, current: object) -> bool:
        """Whether inputs recorded under `recorded` (a build or backup) may feed
        a new job of `current`.

        Exact equality keeps the previous behavior. Otherwise only the injected
        rotation lineage can link two different principals; it grants no
        authority of its own (the current principal is authenticated and its
        scope/lease checked elsewhere). Synchronous: no await is introduced
        into admission. Any callback failure fails closed.
        """
        if recorded == current:
            return True
        if type(recorded) is not str or type(current) is not str or not recorded or not current:
            return False
        lineage = self.principal_lineage
        if lineage is None:
            return False
        try:
            return lineage(recorded, current) is True
        except Exception:
            return False

    def _installed_elf(self) -> str | None:
        """ELF digest of the verified flash that is current on the serial device.

        Flash selects the receipt only after readback and same-device boot, so its plan
        names the image the device reports; the configured digest may be an older BIN pin.
        """
        serial = self.settings.serial
        if serial is None:
            return None
        store = self._store()
        for device_id, registration in self.settings.flash_devices.items():
            if registration.selector != serial.selector:
                continue
            current = store.firmware_current(device_id)
            job = store.job(current["completed_job"]) if current else None
            plan = store.plan(job["plan_hash"]) if job else None
            elf = plan.get("expected_elf_sha256") if plan else None
            if (
                current is not None
                and current["kind"] == "artifact_bundle"
                and type(elf) is str
                and re.fullmatch(r"[a-f0-9]{64}", elf)
            ):
                return elf
        return None

    def _store(self) -> Store:
        if self.store is None:
            raise BrokerError("broker_not_running")
        return self.store

    async def start(self) -> None:
        self.settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self._device_lock.acquire()
            self._state_lock.acquire()
        except Timeout as exc:
            self._device_lock.release()
            raise BrokerError("broker_already_running") from exc
        try:
            self.store = Store(
                self.settings.state_dir / "history.sqlite3",
                on_commit=self.operator_changes.notify,
            )
            if os.name != "nt":
                os.chmod(self.settings.state_dir / "history.sqlite3", 0o600)
            self.store.ledger.on_refused = partial(self.logs.append, Event.TRANSITION_REFUSED)
            self.store.recover()
            self.tickets.void_stale()
            self.deferred.cancel_stale()
            self.logs.append(Event.STARTED)
            self.worker = asyncio.create_task(self._work(), name="single-device-worker")
            self.profile_jobs.start()
            self.maintenance = asyncio.create_task(
                self._maintain(), name="single-device-maintenance"
            )
        except BaseException:
            if self.store:
                self.store.close()
                self.store = None
            self._state_lock.release()
            self._device_lock.release()
            raise

    async def close(self) -> None:
        if self.store is None:
            return
        self.closing = True
        # Wake operator event streams so they end instead of holding shutdown open.
        self.operator_changes.notify()
        for app_run in self.app_sessions.jobs.values():
            app_run.cancelled.set()
        # Release completed private output before any service shutdown can yield.
        # Denying new reads alone must not leave these bytes retained in RAM.
        self.captures.clear()
        self.device_observations.clear()
        await self.home_recovery.close()
        await self.profile_jobs.close()
        self.firmware_build.request_stop()
        self.firmware_flash.request_stop()
        self._flash_bindings.clear()
        self._execution_bindings.clear()
        if self.maintenance:
            self.maintenance.cancel()
            try:
                await self.maintenance
            except asyncio.CancelledError:
                pass
            self.maintenance = None
        for request_id in tuple(self.waiters):
            self._end_wait(self.device_requests[request_id], "cancelled", "broker_shutdown")
        self._cancel_queued("broker_shutdown")
        if self.worker:
            # Never cancel the device task or release its lock during an active workflow.
            await self.queue.put(None)
            await asyncio.shield(self.worker)
        if (
            self._physical_busy()
            or self.firmware_build.process.uncertain
            or self.profile_jobs.uncertain
        ):
            # An unconfirmed serial close must not advertise a free device or
            # release the broker lock. Only OS process teardown ends this hold.
            raise BrokerError("device_close_unconfirmed")
        if self.session:
            self._end_ownership("released", "broker_shutdown")
        for work in self.work_sessions.values():
            if work.state == "open":
                work.state = "closed"
                self._store().set_work_session(work.id, "closed", "broker_shutdown")
        self.captures.clear()
        self.device_observations.clear()
        self.logs.append(Event.STOPPED)
        self.job_logs.close()
        self.store.close()
        self.store = None
        self.app_sessions.jobs.clear()
        self._state_lock.release()
        self._device_lock.release()

    def _end_wait(self, request: DeviceWait, state: str, reason: str) -> None:
        self._store().set_request(request.id, state, reason)
        request.state = state
        if request.id in self.waiters:
            self.waiters.remove(request.id)
            self._queue_sequence += 1
            self.operator_changes.notify()

    @property
    def session(self) -> Session | None:
        """The current device lease; `self.leases` is its only writer."""
        return self.leases.current

    @session.setter
    def session(self, value: Session | None) -> None:
        # Test seam only. Production code grants through `leases.grant` and releases
        # through `_end_ownership`.
        self.leases.overwrite(value)

    def _end_ownership(self, state: str, reason: str) -> None:
        """The only release path; refused while physically busy (jobs.md section 3.2)."""

        def finalize(session: Session) -> None:
            for intent in tuple(self._execution_intents.values()):
                self._cancel_execution_intent(intent, reason)
            if session.request_id is not None:
                self._store().set_request(session.request_id, state, reason)
                request = self.device_requests.get(session.request_id)
                if request is not None:
                    request.state = state

        try:
            ended = self.leases.end(finalize)
        except ReleaseRefused:
            raise BrokerError("active_job_cannot_release") from None
        if ended is None:
            return
        self._queue_sequence += 1
        self.operator_changes.notify()
        self.logs.append(Event.EXPIRED if state == "expired" else Event.RELEASED)

    def maintenance_tick(self) -> None:
        """Single-event-loop transition point. No awaits or hardware opens here."""
        self._prune_captures()
        self._prune_device_observations()
        for app_run in self.app_sessions.jobs.values():
            app_run.events.expire()
        if self.store is None:
            return
        self.home_recovery.maintain()
        now = self.clock()
        for work in self.work_sessions.values():
            if work.state == "open" and now >= work.deadline:
                self._store().set_work_session(work.id, "expired", "work_session_expired")
                work.state = "expired"
        for request_id in tuple(self.waiters):
            request = self.device_requests[request_id]
            if request.job_id is not None:
                if now >= request.deadline:
                    self._end_wait(request, "expired", "wait_expired")
                elif not self._owner_live(request.principal_id, request.origin):
                    self._end_wait(request, "cancelled", "principal_not_authorized")
                continue
            work = self.work_sessions[request.session_id]
            if work.state != "open" or now >= request.deadline:
                self._end_wait(request, "expired", "wait_expired")
            elif not self._principal_live(work):
                self._end_wait(request, "cancelled", "principal_not_authorized")
        session = self.session
        if session is not None:
            owning_work = self.work_sessions.get(session.work_session_id or "")
            if owning_work is not None:
                if owning_work.state not in ("open", "expired") or not self._principal_live(
                    owning_work
                ):
                    self.leases.revoke(session, now)
                elif owning_work.state == "expired":
                    # Clock expiry of the work session: like lease expiry, it ends an
                    # idle lease but does not revoke a running job.
                    self.leases.shorten(session, now)
            if (
                owning_work is None
                and session.principal_id is not None
                and self.principal_valid is not None
            ):
                try:
                    live = self.principal_valid(
                        session.principal_id, session.owner, frozenset({"read", "control"})
                    )
                except Exception:
                    live = False
                if live is not True:
                    self.leases.revoke(session, now)
            if now >= session.deadline:
                self._cancel_queued("lease_expired")
                if not self._physical_busy():
                    self._end_ownership("expired", "lease_expired")
        self._release_finished_job_lease()
        self._prune_execution_intents()
        self._deferred_tick()
        self._tickets_tick(now)
        if (
            self.closing
            or self.session is not None
            or self._physical_busy()
            or self._execution_uncertain()
            or not self.waiters
        ):
            return
        if self.hold is not None:
            # A reservation is the only thing that may take the slot while it lasts.
            held = [
                w for w in self.waiters if self.device_requests[w].ticket_id == self.hold.ticket_id
            ]
            if not held:
                return
            request = self.device_requests[held[0]]
        else:
            request = self.device_requests[self.waiters[0]]
        if request.job_id is not None:
            self._grant_job_lease(request)
            return
        work = self.work_sessions[request.session_id]
        # Recheck directly before the durable transition; no token is cached.
        if not self._principal_live(work):
            self._end_wait(request, "cancelled", "principal_not_authorized")
            return
        grant_now = self.clock()
        if grant_now >= work.deadline or grant_now >= request.deadline:
            self._end_wait(request, "expired", "wait_expired")
            if grant_now >= work.deadline:
                self._store().set_work_session(work.id, "expired", "work_session_expired")
                work.state = "expired"
            return
        lease = Session(
            secrets.token_hex(32),
            uuid4().hex,
            work.owner,
            min(grant_now + request.lease_seconds, work.deadline),
            work.principal_id,
            work.id,
            request.id,
            request.ticket_id,
        )
        self._store().set_request(request.id, "owning", lease_id=lease.id)
        request.state = "owning"
        request.lease_id = lease.id
        self.waiters.remove(request.id)
        if self.hold is not None and self.hold.ticket_id == request.ticket_id:
            self.hold = None
            self.tickets.set_hold(request.ticket_id or "", "ended")
        self.leases.grant(lease)
        self._queue_sequence += 1
        self.operator_changes.notify()
        self.logs.append(Event.ACQUIRED)

    async def _maintain(self) -> None:
        while not self.closing:
            await asyncio.sleep(0.25)
            self.maintenance_tick()

    def _expire(self) -> None:
        self.maintenance_tick()

