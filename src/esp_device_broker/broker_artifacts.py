"""Durable job logs, captures, operator image review, and app events."""

import base64
import math
import secrets
from typing import TYPE_CHECKING, Any

from .app_models import AppCommandRequest, AppEventsRequest
from .broker_types import (
    _CAPTURE_READ_TESTS,
    _NON_DEVICE_LOG_TESTS,
    _TERMINAL_LOG_STATES,
    BrokerError,
    RetainedCapture,
    RetainedDeviceObservation,
    digest_plan,
)
from .capture import CapturedImage
from .job_logs import DeviceLogTap, JobLog
from .lease_manager import Session as Session  # re-exported: callers import it from here
from .models import (
    FLASH_TESTS,
    LogRequest,
    TestName,
)
from .store import Store

if TYPE_CHECKING:
    from .broker import Broker


class BrokerArtifactsMixin:
    def _prune_captures(self: "Broker") -> None:  # type: ignore[misc]
        now = self.clock()
        for job_id, retained in tuple(self.captures.items()):
            if now >= retained.deadline:
                del self.captures[job_id]
                self.operator_changes.notify()

    def _prune_device_observations(self: "Broker") -> None:  # type: ignore[misc]
        now = self.clock()
        for job_id, retained in tuple(self.device_observations.items()):
            if not math.isfinite(now) or now >= retained.deadline:
                self.device_observations.pop(job_id, None)
                self.operator_changes.notify()

    def _device_observation(self: "Broker", job_id: str) -> RetainedDeviceObservation:  # type: ignore[misc]
        self._store()
        self._prune_device_observations()
        retained = self.device_observations.get(job_id)
        job = self._store().job(job_id)
        if self.closing or retained is None or job is None or job["state"] != "succeeded":
            raise BrokerError("device_logs_not_available")
        try:
            authorized = (
                self.principal_valid is not None
                and self.principal_valid(
                    retained.principal_id, retained.origin, frozenset({"read"})
                )
                is True
            )
        except Exception:
            authorized = False
        now = self.clock()
        current_job = None if self.closing else self._store().job(job_id)
        if (
            not authorized
            or self.closing
            or current_job is None
            or current_job["state"] != "succeeded"
            or not math.isfinite(now)
            or now >= retained.deadline
            or self.device_observations.get(job_id) is not retained
        ):
            if self.device_observations.get(job_id) is retained:
                self.device_observations.pop(job_id, None)
                self.operator_changes.notify()
            raise BrokerError("device_logs_not_available")
        return retained

    def _open_job_log(self: "Broker", job_id: str, principal_id: str, kind: str) -> JobLog | None:  # type: ignore[misc]
        """Open one job's durable log; prune never removes queued/running jobs."""
        if not principal_id:
            self._job_log_failures.add(job_id)
            return None
        try:
            store = self._store()
            active = {
                str(row[0])
                for row in store.db.execute(
                    "SELECT id FROM jobs WHERE state IN ('queued','running','awaiting_approval')"
                )
            }
            return self.job_logs.begin(
                job_id, principal_id, kind, keep=active, tiers=self._job_log_tiers(store)
            )
        except Exception:
            self._job_log_failures.add(job_id)
            return None

    @staticmethod
    def _job_log_tiers(store: Store) -> dict[str, int]:
        """Retention value per job for log pruning; unlisted ids rank 0.

        0: succeeded non-flash job (evicted first); 1: other ordinary jobs;
        2: needs_review, any flash/backup/restore job, or a job that produced an LKG.
        """
        flash = tuple(test.value for test in FLASH_TESTS)
        tiers: dict[str, int] = {}
        try:
            rows = store.db.execute(
                "SELECT j.id, j.state, json_extract(p.payload,'$.test') FROM jobs j "
                "LEFT JOIN plans p ON p.hash=j.plan_hash"
            ).fetchall()
            for job_id, state, test in rows:
                if state == "needs_review" or test in flash:
                    tiers[str(job_id)] = 2
                elif state != "succeeded":
                    tiers[str(job_id)] = 1
            for (job_id,) in store.db.execute(
                "SELECT completed_job FROM firmware_lkg_history "
                "UNION SELECT completed_job FROM firmware_lkg"
            ).fetchall():
                tiers[str(job_id)] = 2
        except Exception:
            # Ranking only orders eviction; plain oldest-first stays safe.
            return tiers
        return tiers

    def _open_device_job_log(  # type: ignore[misc]
        self: "Broker", job_id: str, principal_id: str | None, test: str
    ) -> tuple[JobLog | None, DeviceLogTap | None]:
        """Unconditionally record what the serial reader receives for a device job.

        Passive only: the backend tees bytes it already read. A store failure
        never fails the job; it is recorded as ``job_log_unavailable``. An app
        session's own control link tees its events/logs into the returned log.
        """
        if test == TestName.APP_SESSION.value:
            return self._open_job_log(job_id, principal_id or "", test), None
        if test in _NON_DEVICE_LOG_TESTS or not hasattr(self.backend, "device_log"):
            return None, None
        job_log = self._open_job_log(job_id, principal_id or "", test)
        if job_log is None:
            return None, None
        tap = DeviceLogTap(job_log)
        self.backend.device_log = tap
        return job_log, tap

    def _close_job_logs(  # type: ignore[misc]
        self: "Broker", job_id: str, job_log: JobLog | None, tap: DeviceLogTap | None
    ) -> None:
        try:
            if hasattr(self.backend, "device_log"):
                self.backend.device_log = None
            if tap is not None:
                tap.finish()
        except Exception:
            # Logging is never allowed to change the job outcome.
            pass
        self._close_durable_logs(job_id, job_log)

    def close_module_job_logs(self: "Broker", job_id: str) -> None:  # type: ignore[misc]
        """Close a registered-project build/source job's durable logs.

        Unlike ``_close_job_logs`` this leaves ``backend.device_log`` alone: such a
        job runs beside a device job and does not own the device tap.
        """
        self._close_durable_logs(job_id, None)

    def _close_durable_logs(self: "Broker", job_id: str, job_log: JobLog | None) -> None:  # type: ignore[misc]
        try:
            durable_logs = [job_log] + [
                getattr(module.logs.get(job_id), "durable", None)
                for module in (self.firmware_build, self.firmware_source, self.firmware_flash)
            ]
            for durable in durable_logs:
                if durable is not None:
                    durable.close()
                    if durable.unavailable:
                        self._job_log_failures.add(job_id)
            if job_id in self._job_log_failures:
                self._job_log_failures.discard(job_id)
                store = self._store()
                job = store.job(job_id)
                plan = store.plan(job["plan_hash"]) if job is not None else None
                # Flash records are committed elsewhere and are left byte-identical.
                if (
                    job is not None
                    and job["state"] not in ("queued", "running")
                    and plan is not None
                    and plan.get("test") not in {test.value for test in FLASH_TESTS}
                ):
                    # Same-state annotation: never changes the committed state/result.
                    store.ledger.annotate(job_id, {"job_log_unavailable": True})
        except Exception:
            # Logging is never allowed to change the job outcome.
            pass

    def _record_flash_outcome(self: "Broker", job_id: str, plan: dict[str, Any]) -> None:  # type: ignore[misc]
        """Persist the structured outcome of every flash/backup/restore the worker ran.

        Runs after the terminal transition and before the job's logs close; it
        only reads committed state and never changes the job outcome.
        """
        try:
            if plan.get("test") not in {test.value for test in FLASH_TESTS}:
                return
            job = self._store().job(job_id)
            if job is None:
                return
            if not self.firmware_flash.record_outcome(plan, job):
                self._job_log_failures.add(job_id)
        except Exception:
            pass

    def _durable_device_logs(self: "Broker", job_id: str, principal_id: str) -> dict[str, Any]:  # type: ignore[misc]
        """Owner-only persisted device text for any terminal job state."""
        job = None if self.closing else self._store().job(job_id)
        if (
            job is None
            or job["state"] not in _TERMINAL_LOG_STATES
            or not isinstance(principal_id, str)
            or not principal_id
        ):
            raise BrokerError("device_logs_not_available")
        owner = self.job_principal(job_id)
        if owner is not None and not secrets.compare_digest(owner, principal_id):
            raise BrokerError("device_logs_not_available")
        report = self.job_logs.device_report(job_id, principal_id)
        if report is None:
            raise BrokerError("device_logs_not_available")
        return {**report, "state": job["state"], "result": job["result"]}

    def read_device_logs(self: "Broker", job_id: str, principal_id: str) -> dict[str, Any]:  # type: ignore[misc]
        """Read only the requesting principal's own device log for a finished job.

        A retained RAM report (succeeded observe/restart) is returned as before;
        otherwise the durable per-job log serves any terminal state.
        """
        try:
            retained = self._device_observation(job_id)
        except BrokerError:
            return self._durable_device_logs(job_id, principal_id)
        if not secrets.compare_digest(retained.principal_id, principal_id):
            raise BrokerError("device_logs_not_available")
        return {
            "job_id": job_id,
            "sha256": retained.observation.sha256,
            "remaining_seconds": max(0, retained.deadline - self.clock()),
            **retained.observation.payload(),
        }

    def operator_device_observation_metadata(self: "Broker", job_id: str) -> dict[str, Any] | None:  # type: ignore[misc]
        """No console text enters the timeline, durable history or public event cache."""
        try:
            retained = self._device_observation(job_id)
        except BrokerError:
            return None
        return {
            "job_id": job_id,
            "sha256": retained.observation.sha256,
            "recipient_principal": retained.principal_id,
            "remaining_seconds": max(0, retained.deadline - self.clock()),
            "metadata": retained.observation.metadata(),
        }

    def _durable_capture(self: "Broker", job_id: str, principal_id: str) -> CapturedImage:  # type: ignore[misc]
        """The persisted copy of a succeeded capture, with the RAM read's checks."""
        job = self._store().job(job_id)
        plan = self._store().plan(job["plan_hash"]) if job is not None else None
        if (
            self.closing
            or job is None
            or plan is None
            or plan.get("test") not in _CAPTURE_READ_TESTS
            or job["state"] != "succeeded"
            or not isinstance(principal_id, str)
            or not principal_id
        ):
            raise BrokerError("capture_not_available")
        loaded = self.capture_store.load(job_id, principal_id)
        if loaded is None:
            raise BrokerError("capture_not_available")
        image, metadata = loaded
        epoch = self.epoch
        valid = self.principal_valid
        try:
            authorized = (
                valid is not None
                and valid(principal_id, metadata["origin"], frozenset({"read"})) is True
            )
        except Exception:
            authorized = False
        if not authorized or self.principal_valid is not valid or self.epoch != epoch:
            raise BrokerError("capture_not_available")
        if self.closing:
            raise BrokerError("capture_not_available")
        return image

    def read_capture(self: "Broker", job_id: str, principal_id: str) -> CapturedImage:  # type: ignore[misc]
        """Read completed pixels after per-request authentication.

        The five-minute RAM copy is served while retained; afterwards (expiry,
        eviction or restart) the saved copy under the state dir, until the
        capture store's count/byte caps prune it.
        """
        self._store()
        self._prune_captures()
        retained = self.captures.get(job_id)
        if retained is None:
            return self._durable_capture(job_id, principal_id)
        job = self._store().job(job_id)
        if (
            self.closing
            or retained is None
            or job is None
            or job["state"] != "succeeded"
            or not secrets.compare_digest(retained.principal_id, principal_id)
        ):
            raise BrokerError("capture_not_available")
        epoch = self.epoch
        valid = self.principal_valid
        try:
            authorized = (
                valid is not None
                and valid(principal_id, retained.origin, frozenset({"read"})) is True
            )
        except Exception:
            authorized = False
        if not authorized or self.principal_valid is not valid or self.epoch != epoch:
            raise BrokerError("capture_not_available")
        if self._operator_capture(job_id) is not retained:
            raise BrokerError("capture_not_available")
        return retained.image

    def _operator_capture(self: "Broker", job_id: str) -> RetainedCapture:  # type: ignore[misc]
        self._store()
        self._prune_captures()
        retained = self.captures.get(job_id)
        job = self._store().job(job_id)
        if self.closing or retained is None or job is None or job["state"] != "succeeded":
            raise BrokerError("capture_not_available")
        return retained

    def _delivery_revision(self: "Broker", job_id: str, retained: RetainedCapture) -> str:  # type: ignore[misc]
        return digest_plan(
            {
                "broker_epoch": self.epoch,
                "job_id": job_id,
                "sha256": retained.image.sha256,
                "principal_id": retained.principal_id,
                "origin": retained.origin,
                "born_utc": retained.born_utc,
                "deadline": retained.deadline,
            }
        )

    def _image_summary(self: "Broker", job_id: str, retained: RetainedCapture) -> dict[str, Any]:  # type: ignore[misc]
        return {
            "job_id": job_id,
            "sha256": retained.image.sha256,
            "source": retained.image.source,
            "recipient_principal": retained.principal_id,
            "born_utc": retained.born_utc,
            "remaining_seconds": max(0, round(retained.deadline - self.clock(), 3)),
            "delivery_state": retained.delivery_state,
            "policy_allowed": False,
        }

    def operator_images(self: "Broker") -> dict[str, Any]:  # type: ignore[misc]
        self._store()
        self._prune_captures()
        if self.closing:
            raise BrokerError("broker_closing")
        images = []
        for job_id, retained in self.captures.items():
            job = self._store().job(job_id)
            if job is not None and job["state"] == "succeeded":
                images.append(self._image_summary(job_id, retained))
        return {"broker_epoch": self.epoch, "images": images}

    def operator_saved_image_summary(self: "Broker", job_id: str) -> dict[str, Any] | None:  # type: ignore[misc]
        """Summary of a succeeded job's saved capture for the local GUI, or None.

        Metadata only: no pixels, origin or storage path. Saved copies do not
        expire on a timer, so ``remaining_seconds`` is None and ``retention``
        says ``saved``; retention caps may still prune them.
        """
        job = self._store().job(job_id)
        plan = self._store().plan(job["plan_hash"]) if job is not None else None
        if (
            self.closing
            or job is None
            or plan is None
            or plan.get("test") not in _CAPTURE_READ_TESTS
            or job["state"] != "succeeded"
        ):
            return None
        metadata = self.capture_store.summary(job_id)
        if metadata is None:
            return None
        owner = self.job_principal(job_id)
        if owner is not None and not secrets.compare_digest(owner, metadata["principal_id"]):
            return None
        return {
            "job_id": job_id,
            "sha256": metadata["sha256"],
            "source": metadata["source"],
            "recipient_principal": metadata["principal_id"],
            "born_utc": metadata["captured_utc"],
            "remaining_seconds": None,
            "retention": "saved",
            "delivery_state": "available",
            "policy_allowed": False,
        }

    def _operator_saved_image(self: "Broker", job_id: str) -> dict[str, Any]:  # type: ignore[misc]
        summary = self.operator_saved_image_summary(job_id)
        if summary is None:
            raise BrokerError("capture_not_available")
        loaded = self.capture_store.load(job_id, summary["recipient_principal"])
        if loaded is None or loaded[0].sha256 != summary["sha256"]:
            raise BrokerError("capture_not_available")
        image = loaded[0]
        if self.closing:
            raise BrokerError("capture_not_available")
        return {
            "broker_epoch": self.epoch,
            **summary,
            "metadata": image.metadata(),
            "image_base64": base64.b64encode(image.png).decode("ascii"),
            "delivery_revision": digest_plan(
                {
                    "broker_epoch": self.epoch,
                    "job_id": job_id,
                    "sha256": image.sha256,
                    "principal_id": summary["recipient_principal"],
                    "born_utc": summary["born_utc"],
                    "retention": "saved",
                }
            ),
        }

    def operator_image(self: "Broker", job_id: str) -> dict[str, Any]:  # type: ignore[misc]
        """The RAM capture while retained, else the job's saved copy (e.g. after restart)."""
        self._store()
        self._prune_captures()
        if job_id not in self.captures:
            return self._operator_saved_image(job_id)
        retained = self._operator_capture(job_id)
        result = {
            "broker_epoch": self.epoch,
            **self._image_summary(job_id, retained),
            "metadata": retained.image.metadata(),
            "image_base64": base64.b64encode(retained.image.png).decode("ascii"),
            "delivery_revision": self._delivery_revision(job_id, retained),
        }
        return result

    def operator_decide_image(  # type: ignore[misc]
        self: "Broker", job_id: str, sha256: str, delivery_revision: str, decision: str
    ) -> dict[str, Any]:
        raise BrokerError("approval_interface_retired")

    def job(self: "Broker", job_id: str) -> dict[str, Any]:  # type: ignore[misc]
        job = self._store().job(job_id)
        if job is None:
            raise BrokerError("job_not_found")
        return job

    def app_command(self: "Broker", request: AppCommandRequest) -> dict[str, Any]:  # type: ignore[misc]
        lease = self._lease(request.session)
        run = self.app_sessions.jobs.get(request.job_id)
        job = self._store().job(request.job_id)
        plan = self._store().plan(job["plan_hash"]) if job else None
        if (
            run is None
            or plan is None
            or plan.get("test") != TestName.APP_SESSION.value
            or plan.get("broker_epoch") != self.epoch
            or plan.get("session_id") != lease.id
            or run.principal != lease.principal_id
            or (request.operation != "status" and self.active_job != request.job_id)
        ):
            raise BrokerError("app_session_not_available")
        valid = self.principal_valid
        try:
            authorized = (
                valid is not None
                and valid(run.principal, lease.owner, frozenset({"read", "control"})) is True
            )
        except Exception:
            authorized = False
        if not authorized:
            raise BrokerError("principal_not_authorized")
        if self.session is not lease or self.clock() >= lease.deadline or self.closing:
            raise BrokerError("app_session_not_available")
        try:
            return run.command(request)
        except ValueError as exc:
            raise BrokerError(str(exc)) from None

    def read_app_events(  # type: ignore[misc]
        self: "Broker", request: AppEventsRequest, principal_id: str
    ) -> dict[str, Any]:
        """RAM events while retained; after expiry/eviction/restart the durable copy."""
        run = self.app_sessions.jobs.get(request.job_id)
        if self.closing:
            raise BrokerError("app_events_not_available")
        if run is None:
            return self._durable_app_events(request, principal_id)
        if run.principal != principal_id:
            raise BrokerError("app_events_not_available")
        try:
            result = run.events.read(principal_id, request)
        except ValueError as exc:
            raise BrokerError(str(exc)) from None
        if result["expired"] and not run.running:
            try:
                return self._durable_app_events(request, principal_id)
            except BrokerError:
                return result
        return result

    def _durable_app_events(  # type: ignore[misc]
        self: "Broker", request: AppEventsRequest, principal_id: str
    ) -> dict[str, Any]:
        """Owner-only persisted app session events/logs for a terminal job."""
        job = self._store().job(request.job_id)
        plan = self._store().plan(job["plan_hash"]) if job is not None else None
        if (
            job is None
            or plan is None
            or plan.get("test") != TestName.APP_SESSION.value
            or job["state"] not in _TERMINAL_LOG_STATES
            or not isinstance(principal_id, str)
            or not principal_id
        ):
            raise BrokerError("app_events_not_available")
        owner = self.job_principal(request.job_id)
        if owner is not None and not secrets.compare_digest(owner, principal_id):
            raise BrokerError("app_events_not_available")
        try:
            result = self.job_logs.app_events_read(request.job_id, principal_id, request)
        except ValueError as exc:
            raise BrokerError(str(exc)) from None
        if result is None:
            raise BrokerError("app_events_not_available")
        return {**result, "state": job["state"], "result": job["result"]}

    def read_logs(self: "Broker", request: LogRequest) -> dict[str, Any]:  # type: ignore[misc]
        return self.logs.read(request)
