"""Device lease, work sessions, waiters, and operator queue controls."""

import secrets
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .broker_types import (
    SERIAL_PORT_OPEN_MEANING,
    USB_PRESENCE_MEANING,
    BrokerError,
    DeviceWait,
    WorkSession,
    digest_plan,
)
from .continuation import (
    TicketError,
)
from .lease_manager import Session as Session  # re-exported: callers import it from here
from .logs import Event
from .models import (
    AcquireRequest,
    CancelDeviceRequest,
    CloseWorkSessionRequest,
    CreateWorkSessionRequest,
    LeaseRequest,
    RenewRequest,
    RequestDeviceRequest,
    ResumeWorkSessionRequest,
)
from .resource_recheck import uncertainty

if TYPE_CHECKING:
    from .broker import Broker


class BrokerSessionsMixin:
    def _lease(self: "Broker", capability: str | None, *, running_job: bool = False) -> Session:  # type: ignore[misc]
        """The live lease for `capability`.

        `running_job=True` (cancel only) also accepts a lease past its deadline while
        a running job keeps it, so the owner can still stop that job.
        """
        self._expire()
        if self.closing:
            raise BrokerError("broker_closing")
        if (
            capability is None
            or self.session is None
            or not secrets.compare_digest(self.session.capability, capability)
        ):
            raise BrokerError("invalid_session")
        if self.clock() >= self.session.deadline and not (
            running_job and self._lease_kept_by_running_job(self.session)
        ):
            raise BrokerError("lease_expired_active_job_retains_ownership")
        return self.session

    def _lease_kept_by_running_job(self: "Broker", lease: Session) -> bool:  # type: ignore[misc]
        """The lease is held past its deadline only because its own job is running."""
        job_id = self.active_job
        if job_id is None or lease.revoked or self.closing or self.session is not lease:
            return False
        job = self._store().job(job_id)
        if job is None or job["state"] != "running":
            return False
        plan = self._store().plan(job["plan_hash"])
        return bool(plan is not None and plan.get("session_id") == lease.id)

    def _connection(self: "Broker") -> dict[str, Any]:  # type: ignore[misc]
        """Keep the broker's own port state apart from USB presence; opens nothing."""
        presence = getattr(self.backend, "usb_presence", None)
        if self.backend.name == "mock":
            usb, source = "not_applicable_mock_backend", None
        elif callable(presence):
            usb, source = presence(), "usb_enumeration_without_opening_port"
        else:
            usb, source = "not_checked_by_status", None
        return {
            "serial_port_open": self.backend.hardware_connected,
            "serial_port_open_meaning": SERIAL_PORT_OPEN_MEANING,
            "usb_presence": usb,
            "usb_presence_source": source,
            "usb_presence_meaning": USB_PRESENCE_MEANING,
        }

    def status(self: "Broker") -> dict[str, Any]:  # type: ignore[misc]
        self._expire()
        store = self._store()
        session = self.session
        uncertain = self._execution_uncertain()
        busy = self._physical_busy()
        pending_review = store.needs_review()
        return {
            "backend": self.backend.name,
            "hardware_connected": self.backend.hardware_connected,
            "connection": self._connection(),
            "ownership_uncertain": bool(getattr(self.backend, "ownership_uncertain", False)),
            "device": self.backend.device,
            "broker_epoch": self.epoch,
            "active_job": self.active_job,
            "profile_active_job": self.profile_jobs.active,
            "profile_queue_depth": self.profile_jobs.queue.qsize(),
            "profile_uncertain": self.profile_jobs._uncertain(),
            "profile_execution_policy": "registered_project",
            "owner": session.owner if session else None,
            "lease_remaining_seconds": max(0, round(session.deadline - self.clock(), 3))
            if session
            else 0,
            "queue_depth": self.queue.qsize(),
            "wait_queue_depth": len(self.waiters),
            "device_hold": self.hold_status(),
            "work_session_count": sum(w.state == "open" for w in self.work_sessions.values()),
            "history": store.counts(),
            "needs_review": pending_review,
            "execution_uncertain": uncertain,
            "safety": {
                "current_resource_uncertain": uncertain,
                "owned_work_active": busy,
                "historical_review_pending": pending_review,
                # Each set runtime latch and its fixed reason. The local operator's
                # explicit re-check clears only latches whose concrete check passes.
                "uncertainty": uncertainty(self),
                "physical_device_state": "not_inferred_from_job_history",
                "required_action": (
                    "inspect_owned_resources_before_new_work"
                    if uncertain
                    else "wait_for_owned_work"
                    if busy
                    else "inspect_job_and_use_explicit_recovery_if_eligible"
                    if pending_review
                    else "none_reported_by_broker"
                ),
                "authorizes_new_work": False,
            },
            "execution_policy": "authenticated_explicit_request",
            "rollback": {
                device_id: store.rollback_state(device_id)
                for device_id in self.settings.flash_devices
            },
            "hardware_backend": "serial_operations_opt_in"
            if self.backend.name == "serial"
            else "available_opt_in_only",
            "tunnel": "external_lifecycle_unknown",
            "tunnel_ingress_enabled": (
                self.settings.tunnel is not None and self.settings.tunnel.ingress_enabled
            ),
        }

    def acquire(  # type: ignore[misc]
        self: "Broker", request: AcquireRequest, *, principal_id: str | None = None
    ) -> dict[str, Any]:
        self._expire()
        if self.closing:
            raise BrokerError("broker_closing")
        if self._execution_uncertain():
            raise BrokerError("recovery_review_required")
        if self.session or self.waiters or self.hold is not None or self._physical_busy():
            raise BrokerError("device_busy")
        if self._store().record_count("device_requests") >= 10000:
            raise BrokerError("history_full_archive_offline")
        lease = Session(
            secrets.token_hex(32),
            uuid4().hex,
            request.owner.value,
            self.clock() + request.lease_seconds,
            principal_id,
        )
        request_id = uuid4().hex
        self._store().put_request(
            request_id, None, request.lease_seconds, state="owning", lease_id=lease.id
        )
        lease.request_id = request_id
        self.leases.grant(lease)
        self._queue_sequence += 1
        self.operator_changes.notify()
        self.logs.append(Event.ACQUIRED)
        return {
            "session": lease.capability,
            "lease_seconds": request.lease_seconds,
            "owner": request.owner.value,
        }

    def require_owner(  # type: ignore[misc]
        self: "Broker", capability: str | None, owner: str, *, principal_id: str | None = None
    ) -> None:
        session = self._lease(capability)
        if session.owner != owner or (
            principal_id is not None and session.principal_id != principal_id
        ):
            raise BrokerError("authenticated_owner_mismatch")

    def renew(self: "Broker", request: RenewRequest) -> dict[str, Any]:  # type: ignore[misc]
        session = self._lease(request.session)
        until = self.clock() + request.lease_seconds
        work = self.work_sessions.get(session.work_session_id or "")
        self.leases.renew(session, until, work.deadline if work is not None else None)
        self._queue_sequence += 1
        self.operator_changes.notify()
        return {"renewed": True, "lease_seconds": request.lease_seconds}

    def release(self: "Broker", request: LeaseRequest) -> dict[str, Any]:  # type: ignore[misc]
        self._lease(request.session)
        if self._physical_busy():
            raise BrokerError("active_job_cannot_release")
        self._cancel_queued("session_released")
        self._end_ownership("released", "session_released")
        self.maintenance_tick()
        return {"released": True}

    @staticmethod
    def _valid_scopes(scopes: frozenset[str], required: str) -> None:
        if not isinstance(scopes, frozenset) or not scopes <= {"read", "control"}:
            raise BrokerError("invalid_session_scopes")
        if "read" not in scopes or required not in scopes:
            raise BrokerError("insufficient_scope")

    def _authorized_work(  # type: ignore[misc]
        self: "Broker",
        resume_token: str,
        principal_id: str,
        scopes: frozenset[str],
        *,
        required: str = "control",
        allow_terminal: bool = False,
    ) -> WorkSession:
        self._store()
        self.maintenance_tick()
        if self.closing:
            raise BrokerError("broker_closing")
        self._valid_scopes(scopes, required)
        work = next(
            (
                item
                for item in self.work_sessions.values()
                if secrets.compare_digest(item.resume_token, resume_token)
            ),
            None,
        )
        if work is None:
            raise BrokerError("invalid_work_session")
        if principal_id != work.principal_id:
            raise BrokerError("authenticated_owner_mismatch")
        if required not in work.scopes:
            raise BrokerError("insufficient_scope")
        if work.state != "open" and not allow_terminal:
            raise BrokerError("work_session_not_open")
        return work

    def _public_request(self: "Broker", request: DeviceWait) -> dict[str, Any]:  # type: ignore[misc]
        lease = self.session
        is_owner = lease is not None and lease.request_id == request.id
        return {
            "request_id": request.id,
            "session_id": request.session_id,
            "state": request.state,
            "position": self.waiters.index(request.id) + 1 if request.id in self.waiters else None,
            "lease_id": request.lease_id,
            "wait_remaining_seconds": max(0, round(request.deadline - self.clock(), 3))
            if request.state == "waiting"
            else 0,
            "lease_remaining_seconds": max(0, round(lease.deadline - self.clock(), 3))
            if is_owner and lease is not None
            else 0,
            "active_job": self.active_job if is_owner else None,
        }

    def _public_work(self: "Broker", work: WorkSession) -> dict[str, Any]:  # type: ignore[misc]
        return {
            "session_id": work.id,
            "owner": work.owner,
            "principal_id": work.principal_id,
            "scopes": sorted(work.scopes),
            "state": work.state,
            "expires_in_seconds": max(0, round(work.deadline - self.clock(), 3)),
            "request_id": work.request_id,
        }

    def _work_result(self: "Broker", work: WorkSession, scopes: frozenset[str]) -> dict[str, Any]:  # type: ignore[misc]
        public = self._public_work(work)
        public["work_session_id"] = public.pop("session_id")
        request = self.device_requests.get(work.request_id or "")
        lease = self.session
        lease_result = None
        if (
            lease is not None
            and lease.work_session_id == work.id
            and work.state == "open"
            and self.clock() < lease.deadline
            and "control" in scopes
            and "control" in work.scopes
        ):
            lease_result = {
                "session": lease.capability,
                "lease_id": lease.id,
                "lease_seconds": max(0, round(lease.deadline - self.clock(), 3)),
                "request_id": lease.request_id,
            }
        return {
            **public,
            "request": self._public_request(request) if request else None,
            "lease": lease_result,
        }

    def create_work_session(  # type: ignore[misc]
        self: "Broker",
        request: CreateWorkSessionRequest,
        *,
        principal_id: str,
        scopes: frozenset[str],
    ) -> dict[str, Any]:
        self._store()
        self.maintenance_tick()
        if self.closing:
            raise BrokerError("broker_closing")
        self._valid_scopes(scopes, "control")
        if type(principal_id) is not str or not 1 <= len(principal_id) <= 128:
            raise BrokerError("invalid_principal")
        if sum(w.state == "open" for w in self.work_sessions.values()) >= (
            self.settings.max_work_sessions
        ):
            raise BrokerError("work_session_limit")
        if self._store().record_count("work_sessions") >= 10000:
            raise BrokerError("history_full_archive_offline")
        work = WorkSession(
            secrets.token_hex(32),
            uuid4().hex,
            request.owner.value,
            principal_id,
            scopes,
            self.clock() + request.ttl_seconds,
        )
        self._store().put_work_session(work.id, self.epoch, work.owner, principal_id, scopes)
        self.work_sessions[work.id] = work
        return {**self._work_result(work, scopes), "resume_token": work.resume_token}

    def resume_work_session(  # type: ignore[misc]
        self: "Broker",
        request: ResumeWorkSessionRequest,
        *,
        principal_id: str,
        scopes: frozenset[str],
    ) -> dict[str, Any]:
        work = self._authorized_work(
            request.resume_token, principal_id, scopes, required="read", allow_terminal=True
        )
        return self._work_result(work, scopes)

    def request_device(  # type: ignore[misc]
        self: "Broker",
        request: RequestDeviceRequest,
        *,
        principal_id: str,
        scopes: frozenset[str],
    ) -> dict[str, Any]:
        work = self._authorized_work(request.resume_token, principal_id, scopes)
        current = self.device_requests.get(work.request_id or "")
        if current is not None and current.state in ("waiting", "owning"):
            return self._work_result(work, scopes)
        if not self._principal_live(work):
            raise BrokerError("principal_not_authorized")
        if self._execution_uncertain():
            raise BrokerError("recovery_review_required")
        if len(self.waiters) >= self.settings.max_waiters:
            raise BrokerError("wait_queue_full")
        if self._store().record_count("device_requests") >= 10000:
            raise BrokerError("history_full_archive_offline")
        waiting = DeviceWait(
            uuid4().hex,
            work.id,
            request.lease_seconds,
            min(self.clock() + request.wait_seconds, work.deadline),
        )
        priority = False
        if request.after is not None:
            # Spending the ticket and taking the queue position are one synchronous step.
            self.maintenance_tick()
            try:
                self.tickets.consume(request.after, work.principal_id)
            except TicketError as exc:
                raise BrokerError(str(exc)) from None
            waiting.ticket_id = request.after
            priority = self.hold is not None and self.hold.ticket_id == request.after
        self._store().put_request(waiting.id, work.id, request.lease_seconds)
        self.device_requests[waiting.id] = waiting
        work.request_id = waiting.id
        work.device_requests[waiting.device_id] = waiting.id
        if priority:
            self.waiters.insert(0, waiting.id)
        else:
            self.waiters.append(waiting.id)
        self._queue_sequence += 1
        self.operator_changes.notify()
        self.maintenance_tick()
        return self._work_result(work, scopes)

    def cancel_device_request(  # type: ignore[misc]
        self: "Broker",
        request: CancelDeviceRequest,
        *,
        principal_id: str,
        scopes: frozenset[str],
    ) -> dict[str, Any]:
        work = self._authorized_work(
            request.resume_token, principal_id, scopes, allow_terminal=True
        )
        waiting = self.device_requests.get(request.request_id)
        if waiting is None:
            raise BrokerError("request_not_found")
        if waiting.session_id != work.id:
            raise BrokerError("request_session_mismatch")
        if waiting.state == "cancelled":
            return {**self._work_result(work, scopes), "cancelled": True}
        if waiting.state != "waiting":
            raise BrokerError("only_waiting_requests_can_be_cancelled")
        self._end_wait(waiting, "cancelled", "client_cancelled_wait")
        self.maintenance_tick()
        return {**self._work_result(work, scopes), "cancelled": True}

    def close_work_session(  # type: ignore[misc]
        self: "Broker",
        request: CloseWorkSessionRequest,
        *,
        principal_id: str,
        scopes: frozenset[str],
    ) -> dict[str, Any]:
        work = self._authorized_work(
            request.resume_token, principal_id, scopes, allow_terminal=True
        )
        if self.session is not None and self.session.work_session_id == work.id:
            if self._physical_busy():
                raise BrokerError("active_job_cannot_release")
            self._cancel_queued("work_session_closed")
            self._end_ownership("released", "work_session_closed")
        waiting = self.device_requests.get(work.request_id or "")
        if waiting is not None and waiting.state == "waiting":
            self._end_wait(waiting, "cancelled", "work_session_closed")
        if work.state == "open":
            self._store().set_work_session(work.id, "closed", "client_closed_session")
            work.state = "closed"
        self.maintenance_tick()
        return {**self._work_result(work, scopes), "closed": True}

    def _queue_revision(self: "Broker") -> str:  # type: ignore[misc]
        return digest_plan({"broker_epoch": self.epoch, "sequence": self._queue_sequence})

    def operator_snapshot(self: "Broker") -> dict[str, Any]:  # type: ignore[misc]
        """Local operator view only. Public identifiers, never either capability."""
        self.maintenance_tick()
        store = self._store()
        lease = self.session
        owner = None
        if lease is not None:
            owner = {
                "lease_id": lease.id,
                "request_id": lease.request_id,
                "session_id": lease.work_session_id,
                "owner": lease.owner,
                "principal_id": lease.principal_id,
                "lease_remaining_seconds": max(0, round(lease.deadline - self.clock(), 3)),
                "release_blocked": self._physical_busy(),
            }
        # Keep every live session and an expired owner that is still physically
        # pinned. Historical rows remain durable but do not grow every GUI poll.
        current_owner = lease.work_session_id if lease is not None else None
        visible_ids = {
            work.id
            for work in self.work_sessions.values()
            if work.state == "open" or work.id == current_owner
        }
        recent_terminal = [
            work for work in reversed(self.work_sessions.values()) if work.id not in visible_ids
        ][:20]
        visible_ids.update(work.id for work in recent_terminal)
        visible_sessions = [
            self._public_work(work)
            for work in self.work_sessions.values()
            if work.id in visible_ids
        ]
        return {
            "broker_epoch": self.epoch,
            "backend": self.backend.name,
            "queue_revision": self._queue_revision(),
            "sessions": visible_sessions,
            "session_history_omitted": store.record_count("work_sessions") - len(visible_sessions),
            "waiters": [self._public_request(self.device_requests[r]) for r in self.waiters],
            "owner": owner,
            "active_job": self.active_job,
            "needs_review": store.needs_review(),
            "execution_uncertain": self._execution_uncertain(),
            "ownership_uncertain": bool(getattr(self.backend, "ownership_uncertain", False)),
            "recovery_requests": store.recovery_requests(),
            "uncertainty": uncertainty(self),
        }

    def operator_cancel_wait(self: "Broker", request_id: str) -> dict[str, Any]:  # type: ignore[misc]
        self.maintenance_tick()
        waiting = self.device_requests.get(request_id)
        if waiting is None:
            raise BrokerError("request_not_found")
        if waiting.state != "waiting":
            raise BrokerError("only_waiting_requests_can_be_cancelled")
        self._end_wait(waiting, "cancelled", "operator_cancelled_wait")
        self.maintenance_tick()
        return {"cancelled": True, "request_id": request_id}

    def operator_stop_job(  # type: ignore[misc]
        self: "Broker", job_id: str, plan_hash: str, broker_epoch: str, principal_id: str
    ) -> dict[str, Any]:
        """Local operator stop of another client's lease job; never a flash write."""
        from . import operator_stop  # operator_stop.py imports this module

        return operator_stop.stop_job(self, job_id, plan_hash, broker_epoch, principal_id)

    def operator_reorder_wait(  # type: ignore[misc]
        self: "Broker",
        request_id: str,
        position: int,
        *,
        expected_revision: str,
    ) -> dict[str, Any]:
        self._store()
        self.maintenance_tick()
        if type(expected_revision) is not str or not secrets.compare_digest(
            expected_revision, self._queue_revision()
        ):
            raise BrokerError("stale_operator_snapshot")
        waiting = self.device_requests.get(request_id)
        if waiting is None:
            raise BrokerError("request_not_found")
        if waiting.state != "waiting":
            raise BrokerError("only_waiting_requests_can_be_reordered")
        if type(position) is not int or not 1 <= position <= len(self.waiters):
            raise BrokerError("invalid_wait_position")
        self.waiters.remove(request_id)
        self.waiters.insert(position - 1, request_id)
        self._queue_sequence += 1
        self.operator_changes.notify()
        return {"reordered": True, "request_id": request_id, "position": position}

    def operator_release_idle(self: "Broker", lease_id: str) -> dict[str, Any]:  # type: ignore[misc]
        self.maintenance_tick()
        if self.session is None or self.session.id != lease_id:
            raise BrokerError("lease_not_found")
        if self._physical_busy():
            raise BrokerError("active_job_cannot_release")
        self._cancel_queued("operator_released_idle")
        self._end_ownership("released", "operator_released_idle")
        self.maintenance_tick()
        return {"released": True, "lease_id": lease_id}
