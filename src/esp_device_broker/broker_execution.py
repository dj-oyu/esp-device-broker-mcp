"""Plan preparation, execution admission, liveness guards, and cancellation."""

import math
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any

from . import build_options
from .broker_types import (
    BrokerError,
    ExecutionIntent,
    RecoveryPointRefusal,
    WorkSession,
    digest_plan,
)
from .build_locations import BuildLocationError
from .cancellation import DeviceStop, device_stop
from .device_failure_outcome import FailureEvidence
from .device_failure_outcome import classify as classify_failure
from .execution_authority import Checkpoint, Gate
from .flash_binding import FlashBinding, prepare_binding
from .flash_lifecycle import FlashFailure
from .flash_manifest import FlashAdmissionError
from .lease_manager import Session as Session  # re-exported: callers import it from here
from .logs import Event
from .models import (
    FLASH_TESTS,
    CancelRequest,
    ExecuteRequest,
    PrepareRequest,
    TestName,
)
from .offload_io import IOMemo, complete, offload
from .source_snapshot import SourceSnapshots

if TYPE_CHECKING:
    from .broker import Broker


class BrokerExecutionMixin:
    execution_uncertain_reason: str | None

    def _cancel_queued(self: "Broker", reason: str) -> None:  # type: ignore[misc]
        store = self._store()
        for intent in tuple(self._execution_intents.values()):
            self._cancel_execution_intent(intent, reason)
        stopping = False
        while not self.queue.empty():
            job_id = self.queue.get_nowait()
            self.queue.task_done()
            if job_id is None:
                stopping = True
            else:
                job = store.job(job_id)
                if job and job["state"] == "queued":
                    cancelled = store.ledger.transition(
                        job_id, "cancelled", reason, expect={"queued"}
                    )
                    self._flash_bindings.pop(job_id, None)
                    self._execution_bindings.pop(job_id, None)
                    if cancelled:
                        self.logs.append(Event.CANCELLED)
        if stopping:
            self.queue.put_nowait(None)

    def _latch_execution(self: "Broker", reason: str) -> None:  # type: ignore[misc]
        self.execution_uncertain = True
        if self.execution_uncertain_reason is None:
            self.execution_uncertain_reason = reason

    def _record_review(  # type: ignore[misc]
        self: "Broker", job_id: str, result: str, diagnostic: dict[str, Any] | None = None
    ) -> None:
        """Move a running job to needs_review; never overwrite a committed outcome.

        If the row already left `running`, the ledger refuses and records the write
        (DESIGN-REDESIGN 2.1). The review it would have required becomes the runtime
        latch, so the lane admits nothing more until restart and review.
        """
        if not self._store().ledger.transition(job_id, "needs_review", result, diagnostic):
            self._latch_execution("job_review_write_refused")

    def _record_failure(  # type: ignore[misc]
        self: "Broker",
        job_id: str,
        result: str,
        diagnostic: dict[str, Any] | None,
        evidence: FailureEvidence,
    ) -> None:
        """End a running device job that raised a failure, by classification.

        `failed` (device state established: close confirmed, no write) keeps the
        result code and leaves other queued jobs alone. Everything else is the
        review barrier: `needs_review` plus cancelling the queue, as before.
        See device_failure_outcome.py for the table.
        """
        if classify_failure(evidence) == "failed":
            if self._store().ledger.transition(job_id, "failed", result, diagnostic):
                self.logs.append(Event.FAILED)
                return
            # The row already left `running`; treat it like a refused review write.
            self._latch_execution("job_failure_write_refused")
        else:
            self._record_review(job_id, result, diagnostic)
        self.logs.append(Event.REVIEW)
        self._cancel_queued("recovery_review_required")

    def _failure_evidence(  # type: ignore[misc]
        self: "Broker", plan: dict[str, Any], job_id: str, code: str
    ) -> FailureEvidence:
        """Observed close/write evidence for a typed failure of the running job."""
        backend = self.backend
        try:
            serial_closed = not (
                backend.active
                or backend.hardware_connected
                or getattr(backend, "ownership_uncertain", False)
            )
        except Exception:
            serial_closed = False
        test = plan.get("test")
        if test in {item.value for item in FLASH_TESTS}:
            write_started, flash_closed = self.firmware_flash.failure_evidence(job_id)
            closed = serial_closed and flash_closed
        else:
            # Serial jobs never call a flash write; the mock workflow models one.
            write_started, closed = test == TestName.WORKFLOW.value, serial_closed
        return FailureEvidence(
            code=code,
            known=True,
            close_confirmed=closed,
            write_possibly_started=write_started,
        )

    def _cancel_execution_intent(self: "Broker", intent: ExecutionIntent, reason: str) -> None:  # type: ignore[misc]
        job = self._store().job(intent.job_id)
        if (
            job
            and job["plan_hash"] == intent.plan_hash
            and job["state"] in ("awaiting_approval", "queued")
        ):
            # Legacy awaiting_approval rows are cleared at startup and are not in the
            # transition table; only a queued row is cancelled here.
            if self._store().ledger.transition(
                intent.job_id, "cancelled", reason, expect={"queued"}
            ):
                self.logs.append(Event.CANCELLED)
        self._execution_intents.pop(intent.job_id, None)
        self._execution_bindings.pop(intent.job_id, None)
        self._flash_bindings.pop(intent.job_id, None)

    def _execution_intent_binding_live(self: "Broker", intent: ExecutionIntent) -> bool:  # type: ignore[misc]
        """Final callback-free identity/deadline checks; never extend an intent."""
        now = self.clock()
        return bool(
            math.isfinite(now)
            and math.isfinite(intent.deadline)
            and now < intent.deadline
            and self._execution_lease_binding_live(intent)
        )

    def _execution_lease_binding_live(  # type: ignore[misc]
        self: "Broker", intent: ExecutionIntent, *, running: bool = False
    ) -> bool:
        """Current lease authority, independent of the fixed admission deadline.

        `running=True` is used only for a job that was already admitted and is
        running under this lease. Such a job keeps its lease until it finishes
        (DESIGN-CONTINUATION-TICKETS.md section 5.3): the lease and work-session
        clocks no longer revoke it. A job-only lease returns no capability, so it
        could never be renewed. Revocation (`Session.revoked`, set when the principal
        or work session loses authority), closing, epoch and identity changes still
        stop it. Admission (`running=False`) keeps every clock check.
        """
        lease, now = self.session, self.clock()
        if (
            self.closing
            or not math.isfinite(now)
            or intent.epoch != self.epoch
            or lease is None
            or not math.isfinite(lease.deadline)
            or (lease.revoked if running else now >= lease.deadline)
            or (intent.lease_ref is not None and lease is not intent.lease_ref)
            or lease.id != intent.lease_id
            or lease.principal_id != intent.principal_id
            or lease.owner != intent.owner
            or lease.work_session_id != intent.work_session_id
        ):
            return False
        if intent.work_session_id is not None:
            work = self.work_sessions.get(intent.work_session_id)
            if (
                work is None
                or work is not intent.work_ref
                or work.state not in (("open", "expired") if running else ("open",))
                or not math.isfinite(work.deadline)
                or (not running and now >= work.deadline)
                or work.principal_id != intent.principal_id
                or work.owner != intent.owner
                or not {"read", "control"} <= work.scopes
            ):
                return False
        return True

    def _execution_intent_live(self: "Broker", intent: ExecutionIntent) -> bool:  # type: ignore[misc]
        if not self._execution_intent_binding_live(intent):
            return False
        job = self._store().job(intent.job_id)
        try:
            plan = self._store().plan(intent.plan_hash)
        except (TypeError, ValueError):
            return False
        return bool(
            self._execution_intents.get(intent.job_id) is intent
            and job is not None
            and job["state"] in ("awaiting_approval", "queued")
            and job["plan_hash"] == intent.plan_hash
            and plan is not None
            and digest_plan(plan) == intent.plan_hash
            and plan.get("job_id") == intent.job_id
            and plan.get("broker_epoch") == intent.epoch
            and plan.get("session_id") == intent.lease_id
            and plan.get("backend") == self.backend.name
            and plan.get("device") == self.backend.device
        )

    def _running_job_binding_live(  # type: ignore[misc]
        self: "Broker", plan: dict[str, Any], intent: ExecutionIntent, *, committing: bool = False
    ) -> bool:
        """Recheck the running job itself after callbacks, including atomic commit."""
        try:
            store = self._store()
            row = store.db.execute(
                "SELECT plan_hash,state,result FROM jobs WHERE id=?", (intent.job_id,)
            ).fetchone()
            if (
                row is None
                or row["plan_hash"] != intent.plan_hash
                or self.active_job != intent.job_id
                or plan.get("job_id") != intent.job_id
                or digest_plan(plan) != intent.plan_hash
                or store.plan(intent.plan_hash) != plan
                # A peer build's still-owned normal teardown is not revoked
                # device authority. Admission and failed cleanup remain gated.
                or self._execution_uncertain(allow_profile_cleanup=True)
                or not self._execution_lease_binding_live(intent, running=True)
                or not self._device_lock.is_locked
                or not self._state_lock.is_locked
                or (committing and not store.db.in_transaction)
            ):
                return False
            return bool(
                row["state"] == "running"
                or (
                    committing
                    and plan.get("test") in {test.value for test in FLASH_TESTS}
                    and row["state"] == "succeeded"
                    and row["result"] == f"firmware_{plan['flash_operation']}_completed"
                )
            )
        except Exception:
            return False

    def pending_execution(self: "Broker", plan_hash: str) -> ExecutionIntent | None:  # type: ignore[misc]
        """A bounded, callback-free lookup for local approval/review only."""
        for intent in self._execution_intents.values():
            if intent.plan_hash == plan_hash and self._execution_intent_live(intent):
                job = self._store().job(intent.job_id)
                if job is not None and job["state"] == "awaiting_approval":
                    return intent
        return None

    def _prune_execution_intents(self: "Broker") -> None:  # type: ignore[misc]
        for intent in tuple(self._execution_intents.values()):
            if not self._execution_intent_live(intent):
                reason = (
                    "execution_intent_expired"
                    if self.clock() >= intent.deadline
                    else "execution_intent_not_available"
                )
                self._cancel_execution_intent(intent, reason)

    def _execution_capacity_full(self: "Broker") -> bool:  # type: ignore[misc]
        awaiting = sum(
            bool((job := self._store().job(intent.job_id)) and job["state"] == "awaiting_approval")
            for intent in self._execution_intents.values()
        )
        return self.queue.qsize() + awaiting >= self.settings.max_queue

    def _execution_uncertain(self: "Broker", *, allow_profile_cleanup: bool = False) -> bool:  # type: ignore[misc]
        """Current resource/state uncertainty, never historical job outcomes.

        Active work is handled separately by the owner/worker queue. These
        latches survive completed callbacks until teardown; an offline review
        cannot clear them. A fresh broker still performs all resource preflights.
        """
        return bool(
            self.execution_uncertain
            or getattr(self.backend, "ownership_uncertain", False)
            or self.firmware_flash.uncertain
            or self.profile_jobs._uncertain(allow_owned_cleanup=allow_profile_cleanup)
        )

    def _physical_busy(self: "Broker") -> bool:  # type: ignore[misc]
        return bool(
            self.active_job is not None
            or self.backend.hardware_connected
            or self.backend.active
            or (self.profile_jobs.active is None and self.firmware_source.active)
            or (self.profile_jobs.active is None and self.firmware_build.process.active)
            or self.firmware_build.process.uncertain
            or self.firmware_build.output_uncertain
            or self.profile_jobs.uncertain
            or self.firmware_flash.active
            or self.firmware_flash.uncertain
            or getattr(self.backend, "ownership_uncertain", False)
        )

    def _principal_live(self: "Broker", work: WorkSession) -> bool:  # type: ignore[misc]
        # Cached request authentication does not authorize a later FIFO grant.
        if self.principal_valid is None:
            return False
        try:
            return (
                self.principal_valid(work.principal_id, work.owner, frozenset({"read", "control"}))
                is True
            )
        except Exception:
            return False

    def prepare(self: "Broker", request: PrepareRequest) -> dict[str, Any]:  # type: ignore[misc]
        session = self._lease(request.session)
        store = self._store()
        if (
            request.test
            in (
                {
                    TestName.APP_SESSION,
                    TestName.CAPTURE,
                    TestName.CLAWPUTER,
                    TestName.FIRMWARE,
                    TestName.RESTART,
                    TestName.BUILD,
                    TestName.SOURCE,
                }
                | FLASH_TESTS
            )
            and session.principal_id is None
        ):
            raise BrokerError("authentication_required")
        if self._execution_uncertain():
            raise BrokerError("recovery_review_required")
        storage = None
        if (
            request.test == TestName.APP_SESSION
            and request.app is not None
            and request.app.start == "resume"
        ):
            raise BrokerError("unsupported")
        try:
            if request.test == TestName.APP_SESSION:
                if request.app is None or request.project_id is not None:
                    raise ValueError("app_plan_invalid")
                details = self.app_sessions.prepare(self.backend, request.app)
            elif request.test in FLASH_TESTS:
                details = self.firmware_flash.prepare(
                    request, session.principal_id or "", self.epoch, session.id
                )
            elif request.test == TestName.SOURCE:
                self.firmware_source.settings = self.settings
                details = self.firmware_source.prepare(request, session.principal_id or "")
                storage = {
                    "source_cache": self.firmware_source.snapshots.usage(request.project_id or "")
                }
            elif request.test == TestName.BUILD:
                if request.source_receipt is not None:
                    self.firmware_source.authorize_receipt(
                        request.project_id or "", request.source_receipt, session.principal_id or ""
                    )
                details = self.firmware_build.prepare(
                    request.project_id,
                    session.principal_id or "",
                    request.source_receipt,
                    request.variant,
                    **build_options.request_kwargs(request),
                )
                storage = self.firmware_build.storage(request.project_id or "")
            else:
                if request.project_id is not None:
                    raise ValueError("project_only_for_build")
                details = self.backend.prepare(request.test)
                if request.test == TestName.CLAWPUTER:
                    from .serial_backend import SerialBackend

                    if not isinstance(self.backend, SerialBackend) or request.javascript is None:
                        raise ValueError("serial_backend_required")
                    details["js_sha256"] = self.backend.js_sources.stage(request.javascript)
        except BuildLocationError as exc:
            raise BrokerError(exc.code) from None
        except FlashFailure as exc:
            if exc.public_details is not None:
                raise RecoveryPointRefusal(str(exc), exc.public_details) from None
            raise BrokerError(str(exc)) from None
        except FlashAdmissionError as exc:
            raise BrokerError(str(exc)) from None
        except ValueError as exc:
            raise BrokerError("backend_preflight_failed") from exc
        payload = {
            "version": 1,
            "broker_epoch": self.epoch,
            "session_id": session.id,
            "device": self.backend.device,
            "backend": self.backend.name,
            "job_id": request.job_id,
            "test": request.test.value,
            **details,
        }
        if request.test in (
            TestName.CLAWPUTER,
            TestName.FIRMWARE,
            TestName.RESTART,
            TestName.APP_SESSION,
        ):
            payload["log_delivery"] = self._log_delivery(session)
        with self._source_plan_guard(payload):
            digest = digest_plan(payload)
            existing = store.job(request.job_id)
            if existing and existing["plan_hash"] != digest:
                raise BrokerError("job_id_conflict")
            if store.plan(digest) is None and store.record_count("plans") >= 10000:
                raise BrokerError("history_full_archive_offline")
            store.put_plan(digest, payload)
        return {
            "plan_hash": digest,
            "plan": payload,
            **({"storage": storage} if storage is not None else {}),
            "approval_required": False,
        }

    def _source_plan_guard(self: "Broker", plan: dict[str, Any]) -> AbstractContextManager[None]:  # type: ignore[misc]
        """Serialize indirect source reservations with reclamation through plan commit.

        Flash preflight checks owned artifacts before this call. Unlike a build
        preflight, it need not resolve source, so explicitly take the cache guard.
        Acquisition never waits: a fetch worker may be awaiting this resident loop.
        Once published, the immutable plan protects its source in retention reads.
        """
        if plan["test"] != TestName.FLASH.value:
            return nullcontext()
        store = self._store()
        job = store.job(plan["build_job_id"])
        build = store.plan(job["plan_hash"]) if job else None
        if build is None:
            raise BrokerError("successful_owned_build_required")
        if build.get("source_receipt") is None:
            return nullcontext()
        return SourceSnapshots(self.settings).cache_guard(build["project_id"])

    @staticmethod
    def _log_delivery(session: Session) -> dict[str, Any]:
        """The immutable plan explicitly names the bounded log recipient."""
        if session.principal_id is None:
            raise BrokerError("authentication_required")
        return {
            "principal_id": session.principal_id,
            "origin": session.owner,
            "retention_seconds": 300,
            "max_received_bytes": 65536,
            "max_lines": 256,
            "max_line_bytes": 1024,
            "max_rendered_bytes": 32768,
        }

    def _runtime_binding(self: "Broker") -> str:  # type: ignore[misc]
        """Callback-free configuration snapshot, separate from observed device proof."""
        config = getattr(self.backend, "config", None)
        return digest_plan(
            {
                "settings": self.settings.model_dump(mode="json"),
                "backend": self.backend.name,
                "device": self.backend.device,
                "backend_config": config.model_dump(mode="json") if config is not None else None,
            }
        )

    def execute(self: "Broker", request: ExecuteRequest) -> dict[str, Any]:  # type: ignore[misc]
        result = self._execute(request, "sync", None)
        assert result is not None
        return result

    async def execute_async(  # type: ignore[misc]
        self: "Broker", request: ExecuteRequest, reauthorize: Callable[[], None] | None = None
    ) -> dict[str, Any]:
        """Admit a request without blocking the loop on firmware file verification.

        (a) Every cheap check, including deduplication, runs synchronously.
        (b) Pure file reads/hashing of the flash binding run in worker threads
            (offload_io); store access stays on the loop.
        (c) Every check of (a) runs again, the binding is recomputed only from
            (b)'s memoized reads and must equal (b)'s snapshot, then the final
            check block and the enqueue follow with no await in between.
        Other plans keep the unchanged synchronous path.
        """
        payload = self._store().plan(request.plan_hash)
        if not isinstance(payload, dict) or payload.get("test") not in {
            t.value for t in FLASH_TESTS
        }:
            return self.execute(request)
        admitted = self._execute(request, "admit", None)
        if admitted is not None:
            return admitted
        memo = IOMemo()

        def verify() -> FlashBinding | None:
            session = self._lease(request.session)
            return self._verify_execution_inputs(request.plan_hash, session, payload)

        async with self._file_verification:
            # A concurrent request for the same plan may have queued it meanwhile.
            admitted = self._execute(request, "admit", None)
            if admitted is not None:
                return admitted
            try:
                snapshot = await offload(verify, memo)
            except BrokerError:
                # The same plan may have been queued (and even finished) meanwhile:
                # a repeated request stays deduplicated rather than refused.
                repeated = self._execute(request, "admit", None)
                if repeated is not None:
                    return repeated
                raise
            if reauthorize is not None:
                reauthorize()
            result = self._execute(request, "commit", (memo, snapshot))
        assert result is not None
        return result

    def _verify_execution_inputs(  # type: ignore[misc]
        self: "Broker", plan_hash: str, session: Session, payload: dict[str, Any]
    ) -> FlashBinding | None:
        """Fresh preflight and flash provenance; firmware file work goes through pure_io."""
        # Fresh preflight preserves device, firmware and registered-tool binding.
        # It cannot grant authority: only this authenticated request can enqueue.
        from .plan_approval import PlanApprovals

        PlanApprovals(self).validate_current(plan_hash, session)
        if payload["test"] in {t.value for t in FLASH_TESTS}:
            return prepare_binding(self, payload)
        return None

    def _execute(  # type: ignore[misc]
        self: "Broker",
        request: ExecuteRequest,
        phase: str,
        prefetched: tuple[IOMemo, FlashBinding | None] | None,
    ) -> dict[str, Any] | None:
        """`phase`: "sync" (all inline), "admit" (stop before file work), "commit"."""
        store = self._store()
        payload = store.plan(request.plan_hash)
        if payload is None or digest_plan(payload) != request.plan_hash:
            raise BrokerError("plan_not_found_or_changed")
        session = self._lease(request.session)
        if payload["broker_epoch"] != self.epoch or payload["session_id"] != session.id:
            raise BrokerError("plan_session_mismatch")
        if payload["backend"] != self.backend.name or payload["device"] != self.backend.device:
            raise BrokerError("plan_backend_mismatch")
        if payload["test"] in (
            TestName.CLAWPUTER.value,
            TestName.FIRMWARE.value,
            TestName.RESTART.value,
            TestName.APP_SESSION.value,
        ) and payload.get("log_delivery") != self._log_delivery(session):
            raise BrokerError("plan_session_mismatch")
        job_id = str(payload["job_id"])
        intent = ExecutionIntent(
            self.epoch,
            request.plan_hash,
            job_id,
            session.id,
            session.principal_id,
            session.owner,
            session.work_session_id,
            session.deadline,
            session,
            self.work_sessions.get(session.work_session_id or ""),
        )
        existing = store.job(job_id)
        if existing:
            if existing["plan_hash"] != request.plan_hash:
                raise BrokerError("job_id_conflict")
            return {**existing, "deduplicated": True}
        if self._execution_uncertain():
            raise BrokerError("recovery_review_required")
        if self._execution_capacity_full():
            raise BrokerError("queue_full")
        if store.record_count("jobs") >= 10000:
            raise BrokerError("history_full_archive_offline")
        if phase == "admit" and payload["test"] in {t.value for t in FLASH_TESTS}:
            return None
        binding = self._runtime_binding()
        flash_binding: FlashBinding | None
        if prefetched is None:
            flash_binding = self._verify_execution_inputs(request.plan_hash, session, payload)
        else:
            memo, snapshot = prefetched
            # Fresh durable checks over the memoized reads only; any new file
            # work would need an await before the enqueue, so refuse instead.
            done, flash_binding = complete(
                partial(self._verify_execution_inputs, request.plan_hash, session, payload),
                memo,
            )
            if not done or flash_binding != snapshot:
                raise BrokerError("execution_intent_not_available")
        # The principal callback, then the callback-free final identity/lease/hash
        # checks; no awaits until the enqueue (execution_authority ENQUEUE).
        refused = self.authority.check(
            Checkpoint.ENQUEUE,
            Gate(
                store=store,
                job_id=job_id,
                plan_hash=request.plan_hash,
                plan=payload,
                lease=session,
                intent=intent,
                runtime_binding=binding,
                flash_binding=flash_binding,
            ),
        )
        if refused is not None:
            raise BrokerError(refused)
        if session.principal_id is None:  # refused above; this only narrows the type
            raise BrokerError("principal_not_authorized")
        store.enqueue_requested(job_id, request.plan_hash, session.principal_id)
        if session.chain_ticket is not None:
            self.tickets.note_consumer(session.chain_ticket, job_id)
        self._execution_intents[job_id] = intent
        self._execution_bindings[job_id] = binding
        if flash_binding is not None:
            self._flash_bindings[job_id] = flash_binding
        self.queue.put_nowait(job_id)
        self.logs.append(Event.QUEUED)
        return {**self.job(job_id), "deduplicated": False}

    def cancel(self: "Broker", request: CancelRequest) -> dict[str, Any]:  # type: ignore[misc]
        # A running job keeps its lease past the deadline; its owner can still stop it.
        session = self._lease(request.session, running_job=True)
        job = self.job(request.job_id)
        plan = self._store().plan(job["plan_hash"])
        if not plan or plan["session_id"] != session.id:
            raise BrokerError("job_session_mismatch")
        stop = device_stop(job["state"], plan["test"])
        if stop is DeviceStop.INTENT:
            intent = self._execution_intents.get(request.job_id)
            if intent is None or not self._execution_intent_live(intent):
                raise BrokerError("execution_intent_not_available")
            self._cancel_execution_intent(intent, "client_cancelled_awaiting_approval")
            return self.job(request.job_id)
        if stop is DeviceStop.APP_EVENT:
            app_run = self.app_sessions.jobs.get(request.job_id)
            if app_run is None:
                raise BrokerError("app_session_not_available")
            app_run.cancelled.set()
            return {**job, "stop_requested": True, "requires_review": False}
        if stop is DeviceStop.SOURCE:
            accepted = self.firmware_source.request_stop(request.job_id)
            return {**job, "stop_requested": accepted, "requires_review": accepted}
        if stop in (DeviceStop.BUILD, DeviceStop.FLASH):
            controller = self.firmware_build if stop is DeviceStop.BUILD else self.firmware_flash
            accepted = controller.request_stop(request.job_id)
            return {**job, "stop_requested": accepted, "requires_review": accepted}
        if stop is DeviceStop.REFUSE:
            raise BrokerError("only_queued_jobs_can_be_cancelled")
        if self._store().ledger.transition(
            request.job_id, "cancelled", "client_cancelled_queued", expect={"queued"}
        ):
            self.logs.append(Event.CANCELLED)
        self._execution_intents.pop(request.job_id, None)
        return self.job(request.job_id)
