"""Background job worker loop, admission, and atomic commit guards."""

from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from .backend import BackendResult, DeviceDisconnected, DeviceOperationFailure
from .broker_types import (
    _CATALOG_INVALIDATING_TESTS,
    BrokerError,
    RetainedCapture,
    RetainedDeviceObservation,
)
from .build_locations import BuildLocationError
from .execution_authority import Checkpoint, Gate
from .firmware_build import BuildPreflightFailure
from .flash_binding import FlashBinding, validate_binding
from .flash_lifecycle import FlashFailure, _bounded_read_diagnostic
from .flash_manifest import FlashAdmissionError
from .job_kinds import AdmittedJob, kind_for, sync_section
from .lease_manager import Session as Session  # re-exported: callers import it from here
from .logs import Event
from .models import (
    TestName,
)
from .offload_io import IOMemo, complete, offload
from .source_snapshot import SourceError

if TYPE_CHECKING:
    from .broker import Broker


class BrokerWorkerMixin:
    async def _prefetch_flash_binding(self: "Broker", job_id: str) -> IOMemo | None:  # type: ignore[misc]
        store = self._store()
        binding = self._flash_bindings.get(job_id)
        row = store.job(job_id) if binding is not None else None
        plan = store.plan(row["plan_hash"]) if row is not None else None
        if binding is None or row is None or row["state"] != "queued" or plan is None:
            return None
        memo = IOMemo()
        async with self._file_verification:
            await offload(partial(validate_binding, self, binding, plan), memo)
        return memo

    def _flash_binding_current(  # type: ignore[misc]
        self: "Broker", binding: FlashBinding, plan: dict[str, Any], reads: IOMemo | None
    ) -> bool:
        if reads is None:
            return validate_binding(self, binding, plan)
        done, valid = complete(partial(validate_binding, self, binding, plan), reads)
        return done and valid is True

    async def _work(self: "Broker") -> None:  # type: ignore[misc]
        """The single device worker: ``admit`` → the kind's executor → ``finish``.

        Only the queue read, the flash-binding prefetch and the executor await.
        ``admit``, ``_accept_result``, ``finish`` and ``_close_admitted`` are
        synchronous sections (DESIGN-REDESIGN §3, stage 3a).
        """
        while True:
            job_id = await self.queue.get()
            try:
                if job_id is None:
                    return
                # Pure file verification for a flash binding runs in worker threads
                # before any check below; those checks then run synchronously
                # through the running transition, using only the memoized reads.
                binding_reads = await self._prefetch_flash_binding(job_id)
                run = self.admit(job_id, binding_reads)
                if run is None:
                    continue
                run.job_log, run.device_tap = self._open_device_job_log(
                    job_id, run.capture_principal, run.test
                )
                result: str | BackendResult = ""
                try:
                    try:
                        result = await kind_for(run.test).execute(self, run)
                        self._accept_result(run, result)
                    except Exception as failure:
                        self.finish(run, result, failure)
                    else:
                        self.finish(run, result, None)
                finally:
                    # Do not keep the last image alive in this suspended worker frame
                    # after the bounded cache expires or is cleared.
                    result = ""
                    self._close_admitted(run)
            except Exception:
                # A failed durable-state operation must not leave an apparently
                # idle lane admitting more work. History is not the runtime latch.
                self._latch_execution("durable_state_operation_failed")
                self.logs.append(Event.REVIEW)
            finally:
                self._worker_job = None
                if job_id is not None:
                    self._flash_bindings.pop(job_id, None)
                    self._execution_bindings.pop(job_id, None)
                    self._execution_intents.pop(job_id, None)
                self.queue.task_done()

    @sync_section
    def admit(self: "Broker", job_id: str, binding_reads: IOMemo | None) -> AdmittedJob | None:  # type: ignore[misc]
        """Admission: every check, then the ``running`` transition, in one loop step.

        Returns None when the job is skipped or was given a terminal reason here.
        The order of the checks is part of the contract (jobs.md section 5). No
        ``await`` may appear in this function (tests/test_stage3a_sync_sections.py).
        """
        store = self._store()
        job = self.job(job_id)
        if job["state"] != "queued":
            return None
        queued_intent = self._execution_intents.get(job_id)
        if queued_intent is None:
            store.ledger.transition(
                job_id, "cancelled", "execution_intent_not_available", expect={"queued"}
            )
            return None
        queued_lease = self.session.id if self.session is not None else None
        self._expire()
        if self.job(job_id)["state"] != "queued":
            return None
        if (
            self.session is None
            or self.session.id != queued_lease
            or self.clock() >= self.session.deadline
            or self.closing
        ):
            store.ledger.transition(job_id, "cancelled", "session_not_available", expect={"queued"})
            return None
        plan = store.plan(job["plan_hash"])
        if plan is None or plan["session_id"] != self.session.id:
            store.ledger.transition(job_id, "needs_review", "plan_not_available", expect={"queued"})
            self._cancel_queued("recovery_review_required")
            return None
        lease = self.session
        if plan["test"] in (
            TestName.CLAWPUTER.value,
            TestName.FIRMWARE.value,
            TestName.RESTART.value,
        ) and plan.get("log_delivery") != self._log_delivery(lease):
            if store.ledger.transition(
                job_id,
                "cancelled",
                "principal_or_lease_no_longer_valid",
                expect={"queued"},
            ):
                self.logs.append(Event.CANCELLED)
            return None
        if lease.principal_id is not None and self.principal_valid is not None:
            try:
                live = self.principal_valid(
                    lease.principal_id, lease.owner, frozenset({"read", "control"})
                )
            except Exception:
                live = False
            if live is not True or self.session is not lease or self.clock() >= lease.deadline:
                # The callback may already have committed a terminal reason;
                # the first committed reason is kept (DESIGN-REDESIGN 2.1).
                if store.ledger.transition(
                    job_id,
                    "cancelled",
                    "principal_or_lease_no_longer_valid",
                    expect={"queued"},
                ):
                    self.logs.append(Event.CANCELLED)
                return None
        current_valid = self.principal_valid
        current_binding = self._execution_bindings.get(job_id)
        flash_binding = self._flash_bindings.get(job_id)
        if flash_binding is not None and not self._flash_binding_current(
            flash_binding, plan, binding_reads
        ):
            self._cancel_execution_intent(queued_intent, "flash_binding_invalid")
            return None
        # The last principal callback, then the durable row and every binding again
        # before any backend work starts: the callbacks above can change the queued
        # row, the original intent, the lease or the clock (execution_authority DISPATCH).
        refused = self.authority.check(
            Checkpoint.DISPATCH,
            Gate(
                store=store,
                job_id=job_id,
                plan_hash=job["plan_hash"],
                plan=plan,
                lease=lease,
                intent=queued_intent,
                runtime_binding=current_binding,
                flash_binding=flash_binding,
                valid=current_valid,
                queued_lease=queued_lease,
            ),
        )
        if refused is not None:
            self._cancel_execution_intent(queued_intent, refused)
            return None
        self._execution_intents.pop(job_id, None)
        if plan["test"] == TestName.BUILD.value:
            self.firmware_build.begin()
        elif plan["test"] == TestName.SOURCE.value:
            self.firmware_source.begin()
        self.active_job = job_id
        self._worker_job = job_id
        capture_principal = self.session.principal_id
        if not store.ledger.transition(job_id, "running"):
            # Unreachable after the final synchronous check; never run unrecorded.
            raise RuntimeError("job_transition_refused")
        return AdmittedJob(
            job_id=job_id,
            store=store,
            job=job,
            plan=plan,
            lease=lease,
            queued_intent=queued_intent,
            current_binding=current_binding,
            flash_binding=flash_binding,
            capture_principal=capture_principal,
        )

    def _on_stage(self: "Broker", run: AdmittedJob, name: str) -> None:  # type: ignore[misc]
        run.store.set_stage(run.job_id, name)
        self.logs.append(Event.STAGE, stage=name)

    def _running_authorized(self: "Broker", run: AdmittedJob) -> bool:  # type: ignore[misc]
        """The RUNNING checkpoint: non-flash executors and their commits."""
        return self.authority.allows(Checkpoint.RUNNING, Gate.admitted(run))

    def _flash_live(self: "Broker", run: AdmittedJob, committing: bool = False) -> bool:  # type: ignore[misc]
        """FLASH_IO between device side effects; FLASH_COMMIT inside the final commit."""
        checkpoint = Checkpoint.FLASH_COMMIT if committing else Checkpoint.FLASH_IO
        return self.authority.allows(checkpoint, Gate.admitted(run))

    @sync_section
    def _accept_result(self: "Broker", run: AdmittedJob, result: str | BackendResult) -> None:  # type: ignore[misc]
        """Validate the executor's result and retain private output, or raise."""
        job_id, plan, lease = run.job_id, run.plan, run.lease
        capture_principal = run.capture_principal
        if plan["test"] == TestName.CAPTURE.value and (
            not isinstance(result, BackendResult) or result.image is None
        ):
            raise BrokerError("capture_result_invalid")
        if plan["test"] in (
            TestName.CLAWPUTER.value,
            TestName.FIRMWARE.value,
            TestName.RESTART.value,
        ) and (not isinstance(result, BackendResult) or result.observation is None):
            raise BrokerError("device_log_result_invalid")
        if isinstance(result, BackendResult) and result.observation is not None:
            if (
                plan["test"]
                not in (TestName.CLAWPUTER.value, TestName.FIRMWARE.value, TestName.RESTART.value)
                or capture_principal is None
                or self.backend.active
                or self.backend.hardware_connected
                or getattr(self.backend, "ownership_uncertain", False)
                or self.session is not lease
                or plan.get("log_delivery") != self._log_delivery(lease)
                or result.observation.reset_sequence_issued
                is not (plan["test"] == TestName.RESTART.value)
                or type(result.observation.capture_gap) is not bool
                or (plan["test"] != TestName.RESTART.value and result.observation.capture_gap)
            ):
                raise BrokerError("device_log_result_invalid")
            # Shutdown may be waiting on another service while this
            # worker finishes. Do not republish private output then.
            if not self.closing:
                # Only the newest report is retained. No text is written to SQLite.
                self.device_observations.clear()
                self.device_observations[job_id] = RetainedDeviceObservation(
                    capture_principal,
                    lease.owner,
                    result.observation,
                    self.clock() + 300,
                    owner_only=run.test == TestName.CLAWPUTER.value,
                )
        if isinstance(result, BackendResult) and result.image is not None:
            if (
                plan["test"] != TestName.CAPTURE.value
                or capture_principal is None
                or self.backend.active
                or self.backend.hardware_connected
                or getattr(self.backend, "ownership_uncertain", False)
                or not 0 < len(result.image.png) <= 200_000
                or result.image.source
                != ("synthetic_fixture" if self.backend.name == "mock" else "render_buffer")
            ):
                raise BrokerError("capture_result_invalid")
            # Durable copy first, unconditionally (also while closing);
            # it is served only after the job commits as succeeded.
            self.capture_store.save(
                job_id,
                capture_principal,
                self.session.owner if self.session is not None else "",
                result.image,
            )
            if not self.closing:
                self._prune_captures()
                while len(self.captures) >= 8:
                    del self.captures[next(iter(self.captures))]
                self.captures[job_id] = RetainedCapture(
                    capture_principal,
                    result.image,
                    self.clock() + 300,
                    self.session.owner if self.session is not None else "",
                    datetime.now(UTC).isoformat(),
                    delivery_state="available",
                )

    @sync_section
    def finish(  # type: ignore[misc]
        self: "Broker",
        run: AdmittedJob,
        result: str | BackendResult,
        failure: Exception | None,
    ) -> None:
        """Terminal handling for an admitted job, in one loop step.

        With ``failure``, map it to its code (the order of the checks is the order
        of the former ``except`` clauses). Otherwise run the kind's synchronous
        commit; a commit that raises is reviewed and latches the lane.
        """
        if failure is not None:
            self._finish_failure(run, failure)
        else:
            self._finish_success(run, result)

    @sync_section
    def _finish_failure(self: "Broker", run: AdmittedJob, failure: Exception) -> None:  # type: ignore[misc]
        job_id, plan = run.job_id, run.plan
        if isinstance(failure, (FlashFailure, FlashAdmissionError)):
            self._record_failure(
                job_id,
                str(failure),
                _bounded_read_diagnostic(failure.code, failure.diagnostic)
                if isinstance(failure, FlashFailure)
                else None,
                self._failure_evidence(plan, job_id, str(failure)),
            )
        elif isinstance(failure, (BuildPreflightFailure, BuildLocationError)):
            self._record_review(
                job_id,
                failure.code,
                failure.public_diagnostic()
                if isinstance(failure, BuildPreflightFailure)
                else {"code": failure.code},
            )
            self.logs.append(Event.REVIEW)
            self._cancel_queued("recovery_review_required")
        elif isinstance(failure, SourceError):
            if plan["test"] == TestName.SOURCE.value:
                self.firmware_source.record_failure(plan, failure.code)
                self._record_review(job_id, failure.code, {"code": failure.code})
            else:
                self._record_review(job_id, "backend_error_no_retry")
            self.logs.append(Event.REVIEW)
            self._cancel_queued("recovery_review_required")
        elif isinstance(failure, DeviceOperationFailure):
            evidence = self._failure_evidence(plan, job_id, failure.code)
            self._record_failure(job_id, failure.code, failure.diagnostic, evidence)
        elif isinstance(failure, DeviceDisconnected):
            self._record_failure(
                job_id,
                "device_disconnected_no_retry",
                None,
                self._failure_evidence(plan, job_id, "device_disconnected_no_retry"),
            )
        else:
            # Never persist the exception string (may contain credentials).
            if plan["test"] == TestName.SOURCE.value:
                self.firmware_source.record_failure(plan, "source_fetch_failed")
                self._record_review(
                    job_id,
                    "source_fetch_failed",
                    {"code": "source_fetch_failed"},
                )
            else:
                self._record_review(job_id, "backend_error_no_retry")
            self.logs.append(Event.REVIEW)
            self._cancel_queued("recovery_review_required")

    @sync_section
    def _finish_success(self: "Broker", run: AdmittedJob, result: str | BackendResult) -> None:  # type: ignore[misc]
        job_id, plan = run.job_id, run.plan
        try:
            completed = result.code if isinstance(result, BackendResult) else result
            terminal_event, needs_review = kind_for(run.test).commit(self, run, result, completed)
        except Exception as failure:
            self._latch_execution("job_final_commit_failed")
            if plan["test"] == TestName.SOURCE.value:
                code = failure.code if isinstance(failure, SourceError) else "source_fetch_failed"
                self.firmware_source.record_failure(plan, code)
                self._record_review(job_id, code, {"code": code})
            else:
                self._record_review(job_id, "firmware_final_commit_failed")
            self.logs.append(Event.REVIEW)
            self._cancel_queued("recovery_review_required")
        else:
            self.logs.append(Event.REVIEW if needs_review else terminal_event)
            if needs_review:
                self._cancel_queued("recovery_review_required")

    @sync_section
    def _close_admitted(self: "Broker", run: AdmittedJob) -> None:  # type: ignore[misc]
        """Cleanup after every admitted job, on any outcome (also on cancellation)."""
        self._record_flash_outcome(run.job_id, run.plan)
        if run.plan.get("test") in _CATALOG_INVALIDATING_TESTS:
            # Whatever the outcome, the running firmware or boot may have changed;
            # a catalog observed before it must not bind the next app session.
            self.app_sessions.invalidate_catalog()
        self._close_job_logs(run.job_id, run.job_log, run.device_tap)
        run.job_log = run.device_tap = None
        # A running registered-project job owns its own source/build activity
        # (as in `_physical_busy`); it must not leave this device job active.
        # A device-lane build/source job still counts its own surviving process.
        profile_owned = self.profile_jobs.active is not None and run.plan["test"] not in (
            TestName.BUILD.value,
            TestName.SOURCE.value,
        )
        if (
            not self.backend.active
            and (profile_owned or not self.firmware_source.active)
            and (profile_owned or not self.firmware_build.process.active)
            and not self.firmware_build.process.uncertain
            and not self.firmware_flash.active
            and not self.firmware_flash.uncertain
        ):
            self.active_job = None
        if self.active_job is None:
            try:
                self.home_recovery.record_closed(
                    run.plan, run.lease.principal_id or "", run.lease.owner
                )
            except Exception:
                # Failure to retain closure evidence never grants recovery.
                pass
        self._expire()
