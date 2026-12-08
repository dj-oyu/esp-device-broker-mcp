"""SQLite is accessed only by the resident broker (or offline operator under its lock)."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from time import monotonic
from types import TracebackType
from typing import Any, Literal

from .console_logs import console_line
from .job_ledger import JobLedger
from .job_outcome import review_summary

# Offline history archive: (table, key column, selection kind). Every row keyed
# by an archived job/plan/registration moves with it; LKG rows never move.
ARCHIVE_KINDS = frozenset({"jobs", "plans", "timeline", "requests", "sessions"})
ARCHIVE_TABLES: tuple[tuple[str, str, str], ...] = (
    ("jobs", "id", "jobs"),
    ("plans", "hash", "plans"),
    ("approvals", "hash", "plans"),
    ("execution_requests", "job_id", "jobs"),
    ("execution_audit", "job_id", "jobs"),
    ("firmware_job_summaries", "job_id", "jobs"),
    ("derby_fixed_trials", "job_id", "jobs"),
    ("build_artifact_references", "job_id", "jobs"),
    ("source_publications", "job_id", "jobs"),
    ("continuation_tickets", "parent_job_id", "jobs"),
    ("deferred_jobs", "job_id", "jobs"),
    ("home_closed_sources", "source_job", "jobs"),
    ("home_recovery_executions", "recovery_job", "jobs"),
    ("home_recovery_approvals", "recovery_job", "jobs"),
    ("home_recovery_audit", "source_job", "jobs"),
    ("timeline_order", "job_id", "timeline"),
    ("device_requests", "id", "requests"),
    ("work_sessions", "id", "sessions"),
)


# Persistent first-registration order, independent of mutable job outcomes.
def initialize_timeline_order(db: sqlite3.Connection) -> None:
    # Add display metadata only: never alter a plan hash, outcome or review flag.
    # Old unexecuted plans have no wall-clock creation time. Preserve their
    # insertion order as an explicitly undated legacy prefix; do not invent dates.
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS timeline_order (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL UNIQUE, created TEXT
        )""")
        if (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name IN "
                "('timeline_plan_registered','timeline_job_registered')"
            ).fetchone()[0]
            == 2
        ):
            return
        db.execute("""INSERT OR IGNORE INTO timeline_order(job_id,created)
            SELECT CASE WHEN length(CAST(p.payload AS BLOB))<=16384 AND json_valid(p.payload)
                THEN json_extract(p.payload,'$.job_id') END, NULL
            FROM plans p
            WHERE CASE WHEN length(CAST(p.payload AS BLOB))<=16384 AND json_valid(p.payload)
                THEN json_type(p.payload,'$.job_id')='text'
                    AND length(json_extract(p.payload,'$.job_id')) BETWEEN 1 AND 64
                    AND NOT EXISTS (SELECT 1 FROM jobs j
                        WHERE j.id=json_extract(p.payload,'$.job_id')) ELSE 0 END
            ORDER BY p.rowid""")
        db.execute("""INSERT OR IGNORE INTO timeline_order(job_id,created)
            SELECT id,created FROM jobs ORDER BY created,rowid""")
        db.execute("""
            CREATE TRIGGER IF NOT EXISTS timeline_plan_registered AFTER INSERT ON plans
            WHEN CASE WHEN length(CAST(NEW.payload AS BLOB))<=16384 AND json_valid(NEW.payload)
                THEN json_type(NEW.payload,'$.job_id')='text'
                    AND length(json_extract(NEW.payload,'$.job_id')) BETWEEN 1 AND 64
                ELSE 0 END
            BEGIN
                INSERT OR IGNORE INTO timeline_order(job_id,created)
                    VALUES(json_extract(NEW.payload,'$.job_id'),CURRENT_TIMESTAMP);
            END;
        """)
        db.execute("""
            CREATE TRIGGER IF NOT EXISTS timeline_job_registered AFTER INSERT ON jobs
            BEGIN
                INSERT OR IGNORE INTO timeline_order(job_id,created) VALUES(NEW.id,NEW.created);
            END;
        """)


class _ObservedConnection(sqlite3.Connection):
    """Notify only after SQLite has committed, including context transactions."""

    on_commit: Callable[[], None] | None = None

    def _notify(self) -> None:
        if self.on_commit is not None:
            try:
                self.on_commit()
            except Exception:
                pass

    def commit(self) -> None:
        super().commit()
        self._notify()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> Literal[False]:
        result = super().__exit__(exc_type, exc_value, traceback)
        if exc_type is None:
            self._notify()
        return result


class Store:
    def __init__(self, path: Path, *, on_commit: Callable[[], None] | None = None) -> None:
        self.path = path
        self._console_jobs: dict[str, float] = {}
        self.db = sqlite3.connect(path, factory=_ObservedConnection)
        self.db.on_commit = on_commit
        self.db.row_factory = sqlite3.Row
        # The only runtime writer of job state (legality enforced in SQL).
        self.ledger = JobLedger(self.db, self._console_state)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS build_artifact_references (
            job_id TEXT PRIMARY KEY, principal TEXT NOT NULL, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_publications (
            receipt TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE,
            project_id TEXT NOT NULL, principal TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS firmware_job_summaries (
            job_id TEXT PRIMARY KEY, principal TEXT NOT NULL, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS firmware_lkg_history (
            receipt TEXT PRIMARY KEY, device_id TEXT NOT NULL, principal TEXT NOT NULL,
            kind TEXT NOT NULL, baseline TEXT NOT NULL, completed_job TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS firmware_lkg (
            device_id TEXT PRIMARY KEY, principal TEXT NOT NULL,
            receipt TEXT NOT NULL, kind TEXT NOT NULL, baseline TEXT NOT NULL,
            completed_job TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS flash_tx (
            tx_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            target_chip TEXT NOT NULL DEFAULT 'esp32s3',
            project_id TEXT NOT NULL DEFAULT '',
            job_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            rollback_lkg_id TEXT,
            rollback_sha256 TEXT,
            rollback_kind TEXT,
            attempted_build_id TEXT,
            attempted_sha256 TEXT,
            phase TEXT NOT NULL,
            error_code TEXT,
            sequence INTEGER NOT NULL,
            updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS plans (
            hash TEXT PRIMARY KEY, payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS approvals (hash TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS home_closed_sources (
            source_job TEXT PRIMARY KEY, payload TEXT NOT NULL, attempted INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS home_recovery_audit (
            sequence INTEGER PRIMARY KEY, source_job TEXT NOT NULL, recovery_job TEXT NOT NULL,
            event TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS home_recovery_approvals (
            recovery_job TEXT PRIMARY KEY, principal_id TEXT NOT NULL, review_revision TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS execution_requests (
            job_id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, principal_id TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS execution_audit (
            sequence INTEGER PRIMARY KEY, job_id TEXT NOT NULL, plan_hash TEXT NOT NULL,
            principal_id TEXT, event TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS operation_migrations (
            version TEXT PRIMARY KEY, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS home_recovery_executions (
            recovery_job TEXT PRIMARY KEY, source_job TEXT NOT NULL UNIQUE,
            source_hash TEXT NOT NULL, recovery_hash TEXT NOT NULL,
            principal_id TEXT NOT NULL, proof TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, state TEXT NOT NULL,
            stage TEXT, result TEXT, diagnostic TEXT, reviewed INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished TEXT
        );
        CREATE TABLE IF NOT EXISTS derby_fixed_trials (
            job_id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, principal_id TEXT NOT NULL,
            raw BLOB NOT NULL, sha256 TEXT NOT NULL, receipt TEXT NOT NULL,
            parsed TEXT, valid INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS work_sessions (
            id TEXT PRIMARY KEY, epoch TEXT NOT NULL, owner TEXT NOT NULL,
            principal_id TEXT NOT NULL, scopes TEXT NOT NULL, state TEXT NOT NULL,
            reason TEXT, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS continuation_tickets (
            ticket_id TEXT PRIMARY KEY, parent_job_id TEXT NOT NULL UNIQUE,
            principal_id TEXT NOT NULL, epoch TEXT NOT NULL, state TEXT NOT NULL,
            reason TEXT, hold TEXT, consumed_by_job TEXT, chain_started REAL NOT NULL,
            chain_total INTEGER, fence_seq INTEGER, created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deferred_jobs (
            job_id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, parent_job_id TEXT NOT NULL,
            principal_id TEXT NOT NULL, origin TEXT NOT NULL, epoch TEXT NOT NULL,
            ticket_id TEXT, wait_id TEXT,
            state TEXT NOT NULL, reason TEXT, resolved_plan_hash TEXT, created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS device_writes (
            id INTEGER PRIMARY KEY CHECK (id=1), seq INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO device_writes(id,seq) VALUES(1,0);
        CREATE TABLE IF NOT EXISTS device_requests (
            id TEXT PRIMARY KEY, session_id TEXT, lease_id TEXT,
            state TEXT NOT NULL, lease_seconds INTEGER NOT NULL,
            reason TEXT, reviewed INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished TEXT
        );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
        if "diagnostic" not in columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN diagnostic TEXT")
        self.db.commit()
        self.migrate_explicit_requests()
        initialize_timeline_order(self.db)

    def migrate_explicit_requests(self) -> None:
        """Retire legacy pending work once; historical grants never become requests."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            marker = "explicit_client_requests_v1"
            if self.db.execute(
                "SELECT 1 FROM operation_migrations WHERE version=?", (marker,)
            ).fetchone():
                return
            self.db.execute("""INSERT INTO execution_audit(job_id,plan_hash,event)
                SELECT id,plan_hash,CASE WHEN state='running'
                    THEN 'legacy_running_quarantined' ELSE 'legacy_pending_cancelled' END
                FROM jobs WHERE state IN ('awaiting_approval','queued','running')""")
            self.db.execute("""UPDATE jobs SET state='cancelled',
                result='explicit_requests_migration_no_replay', finished=CURRENT_TIMESTAMP
                WHERE state IN ('awaiting_approval','queued')""")
            self.db.execute("""UPDATE jobs SET state='needs_review', reviewed=0,
                result='explicit_requests_migration_running_uncertain', finished=CURRENT_TIMESTAMP
                WHERE state='running'""")
            # Keep the old grants and decision records as historical evidence.
            # No new execution path reads them or turns them into client intent.
            self.db.execute("INSERT INTO operation_migrations(version) VALUES(?)", (marker,))

    def recover(self) -> None:
        self.db.execute("""UPDATE jobs SET state='cancelled',
            result='broker_restart_no_replay', finished=CURRENT_TIMESTAMP
            WHERE state='awaiting_approval'""")
        self.db.execute("""UPDATE jobs SET state='cancelled',
            result='broker_restart_no_replay', finished=CURRENT_TIMESTAMP
            WHERE state='queued'""")
        self.db.execute("""UPDATE jobs SET state='needs_review', reviewed=0,
            result='broker_restart_no_replay', finished=CURRENT_TIMESTAMP
            WHERE state='running'""")
        self.db.execute("""UPDATE device_requests SET state='needs_review',
            reason='broker_restart_no_replay', finished=CURRENT_TIMESTAMP
            WHERE state IN ('waiting','owning')""")
        self.db.execute("""UPDATE work_sessions SET state='needs_review',
            reason='broker_restart_no_resume' WHERE state='open'""")
        self.db.commit()

    def needs_review(self) -> bool:
        return bool(
            self.db.execute(
                """SELECT 1 FROM jobs WHERE state='needs_review' AND reviewed=0
                UNION ALL SELECT 1 FROM device_requests
                WHERE state='needs_review' AND reviewed=0 LIMIT 1"""
            ).fetchone()
        )

    def home_source(self, source_job: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM home_closed_sources WHERE source_job=?", (source_job,)
        ).fetchone()
        return dict(payload=json.loads(row["payload"]), attempted=row["attempted"]) if row else None

    def home_audit(self, source: str, recovery: str, event: str) -> None:
        if self.db.execute("SELECT count(*) FROM home_recovery_audit").fetchone()[0] >= 50000:
            raise ValueError("home_recovery_history_full")
        self.db.execute(
            "INSERT INTO home_recovery_audit(source_job,recovery_job,event) VALUES(?,?,?)",
            (source, recovery, event),
        )

    def audit_execution(self, job_id: str, plan_hash: str, principal_id: str, event: str) -> None:
        """Append one committed execution_audit row (for example an operator stop)."""
        with self.db:
            self.db.execute(
                "INSERT INTO execution_audit(job_id,plan_hash,principal_id,event) VALUES(?,?,?,?)",
                (job_id, plan_hash, principal_id, event),
            )

    def record_home_closed(self, source: str, payload: dict[str, Any]) -> None:
        with self.db:
            result = self.db.execute(
                "INSERT OR IGNORE INTO home_closed_sources(source_job,payload) VALUES(?,?)",
                (source, json.dumps(payload, sort_keys=True)),
            )
            if result.rowcount:
                self.home_audit(source, "", "source_close_confirmed")

    def consume_home_attempt(
        self,
        source: str,
        recovery: str,
        expected: dict[str, Any],
        recovery_hash: str,
        principal_id: str,
    ) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.home_source(source) != dict(payload=expected, attempted=0):
                raise ValueError("home_recovery_source_changed")
            origin, current = self.job(source), self.job(recovery)
            if (
                origin is None
                or origin["state"] != "needs_review"
                or origin["reviewed"]
                or origin["plan_hash"] != expected["plan_hash"]
                or current is None
                or current["state"] != "queued"
                or current["plan_hash"] != recovery_hash
                or expected.get("principal_id") != principal_id
                or self.db.execute(
                    "SELECT 1 FROM execution_requests WHERE job_id=? AND plan_hash=? "
                    "AND principal_id=?",
                    (recovery, recovery_hash, principal_id),
                ).fetchone()
                is None
            ):
                raise ValueError("home_recovery_source_changed")
            self.db.execute(
                "UPDATE home_closed_sources SET attempted=1 WHERE source_job=?", (source,)
            )
            self.db.execute(
                "UPDATE jobs SET state='running' WHERE id=? AND state='queued'",
                (recovery,),
            )
            self.home_audit(source, recovery, "attempt_consumed")
            self.db.execute(
                "INSERT INTO home_recovery_executions"
                "(recovery_job,source_job,source_hash,recovery_hash,principal_id,proof) "
                "VALUES(?,?,?,?,?,?)",
                (
                    recovery,
                    source,
                    expected["plan_hash"],
                    recovery_hash,
                    principal_id,
                    json.dumps(expected, sort_keys=True),
                ),
            )

    def finish_home_recovery(
        self,
        source: str,
        recovery: str,
        source_hash: str,
        recovery_hash: str,
        guard: Callable[[], bool],
    ) -> None:
        def matches() -> bool:
            row = self.job(source)
            current = self.job(recovery)
            proof = self.home_source(source)
            execution = self.db.execute(
                "SELECT * FROM home_recovery_executions WHERE recovery_job=? AND source_job=? "
                "AND source_hash=? AND recovery_hash=?",
                (recovery, source, source_hash, recovery_hash),
            ).fetchone()
            return bool(
                row is not None
                and row["state"] == "needs_review"
                and row["reviewed"] == 0
                and row["plan_hash"] == source_hash
                and current is not None
                and current["state"] == "running"
                and current["plan_hash"] == recovery_hash
                and proof is not None
                and proof["attempted"] == 1
                and execution is not None
                and execution["principal_id"] == proof["payload"].get("principal_id")
                and json.loads(execution["proof"]) == proof["payload"]
            )

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not matches():
                raise ValueError("home_recovery_source_changed")
            self.home_audit(source, recovery, "fresh_home_and_close_confirmed")
            # Audit hooks and authentication callbacks can expire or revoke the
            # request. Check authority and all durable bindings after both, with
            # no callback between these final checks and the state update.
            if guard() is not True or not matches():
                raise ValueError("home_recovery_final_commit_not_authorized")
            # Preserve the failed result; only confirmed physical HOME resolves
            # this source's uncertainty barrier, never a manual decision.
            self.db.execute("UPDATE jobs SET reviewed=1 WHERE id=?", (source,))
            self.db.execute(
                "UPDATE jobs SET state='succeeded',result='fresh_home_closed',"
                "finished=CURRENT_TIMESTAMP WHERE id=?",
                (recovery,),
            )

    def put_plan(self, digest: str, payload: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO plans VALUES (?, ?)",
            (digest, json.dumps(payload, sort_keys=True)),
        )
        self.db.commit()

    def record_source_publication(
        self, receipt: str, job_id: str, project_id: str, principal: str
    ) -> None:
        """Durable intent before filesystem publication; no success authority."""
        if re.fullmatch(r"[a-f0-9]{64}", receipt) is None:
            raise ValueError("source_publication_invalid")
        job = self.job(job_id)
        plan = self.plan(job["plan_hash"]) if job is not None else None
        if (
            job is None
            or job["state"] != "running"
            or plan is None
            or plan.get("project_id") != project_id
            or plan.get("source_principal") != principal
            or plan.get("test") != "firmware_fetch_source"
        ):
            raise ValueError("source_publication_not_authorized")
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO source_publications VALUES(?,?,?,?)",
                (receipt, job_id, project_id, principal),
            )
            row = self.db.execute(
                "SELECT * FROM source_publications WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None or tuple(row) != (receipt, job_id, project_id, principal):
                raise ValueError("source_publication_conflict")

    def plan(self, digest: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT payload FROM plans WHERE hash=?", (digest,)).fetchone()
        return json.loads(row[0]) if row else None

    def job(self, job_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["diagnostic"] = json.loads(row["diagnostic"]) if row["diagnostic"] else None
        result["review"] = review_summary(row["state"], row["reviewed"])
        return result

    def add_job(self, job_id: str, digest: str) -> None:
        self.db.execute(
            "INSERT INTO jobs (id,plan_hash,state) VALUES (?,?,'queued')", (job_id, digest)
        )
        self.db.commit()

    def enqueue_requested(self, job_id: str, digest: str, principal_id: str) -> None:
        """Commit one explicit request and its audit without consulting legacy grants.

        The broker authenticates scopes, lease and device before admission and
        again before I/O. This receipt records that request; it is no reusable
        authority, and startup never reconstructs a queue from these rows.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            plan = self.plan(digest)
            if (
                not isinstance(principal_id, str)
                or not principal_id
                or plan is None
                or plan.get("job_id") != job_id
                or hashlib.sha256(
                    json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                != digest
                or (plan.get("principal_id") is not None and plan["principal_id"] != principal_id)
            ):
                raise ValueError("explicit_request_invalid")
            self.db.execute(
                "INSERT INTO jobs(id,plan_hash,state) VALUES(?,?,'queued')", (job_id, digest)
            )
            self.db.execute(
                "INSERT INTO execution_requests(job_id,plan_hash,principal_id) VALUES(?,?,?)",
                (job_id, digest, principal_id),
            )
            self.db.execute(
                "INSERT INTO execution_audit(job_id,plan_hash,principal_id,event) "
                "VALUES(?,?,?,'client_requested')",
                (job_id, digest, principal_id),
            )

    def set_job(
        self,
        job_id: str,
        state: str,
        result: str | None = None,
        diagnostic: dict[str, Any] | None = None,
    ) -> None:
        """Unguarded state setter for test fixtures and synthetic history only.

        Runtime code must use `self.ledger` (`JobLedger.transition`/`annotate`); a
        structural test keeps `set_job` out of `src/`.
        """
        terminal = state not in ("awaiting_approval", "queued", "running")
        self.db.execute(
            """UPDATE jobs SET state=?, result=?, diagnostic=?,
            finished=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END WHERE id=?""",
            (state, result, json.dumps(diagnostic) if diagnostic else None, terminal, job_id),
        )
        self.db.commit()
        self._console_state(job_id, state)

    def _console_state(self, job_id: str, state: str) -> None:
        # Observability must never affect a committed job or its authorization.
        try:
            if state == "running" and job_id not in self._console_jobs:
                if len(self._console_jobs) >= 64:
                    self._console_jobs.pop(next(iter(self._console_jobs)))
                self._console_jobs[job_id] = monotonic()
                console_line(job_id, "started")
            elif state in ("succeeded", "failed", "cancelled", "needs_review"):
                started = self._console_jobs.pop(job_id, None)
                if started is not None:
                    elapsed = max(0.0, monotonic() - started)
                    console_line(job_id, f"{state}; elapsed {elapsed:.1f}s")
        except Exception:
            pass

    def firmware_current(self, device_id: str) -> dict[str, Any] | None:
        """The device's current verified firmware, whichever principal installed it.

        `principal` on the row records who installed it; it does not scope the lookup.
        """
        row = self.db.execute(
            "SELECT * FROM firmware_lkg WHERE device_id=?", (device_id,)
        ).fetchone()
        return dict(row) if row else None

    def firmware_known(self, device_id: str, receipt: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM firmware_lkg_history WHERE device_id=? AND receipt=?",
            (device_id, receipt),
        ).fetchone()
        return dict(row) if row else None

    def begin_flash_tx(
        self,
        *,
        tx_id: str,
        device_id: str,
        job_id: str,
        operation: str,
        rollback_lkg_id: str | None,
        rollback_sha256: str | None,
        rollback_kind: str | None,
        attempted_build_id: str | None,
        attempted_sha256: str | None,
        target_chip: str = "esp32s3",
        project_id: str = "",
        phase: str = "writing",
    ) -> dict[str, Any]:
        """Write-ahead flash transaction persisted BEFORE hardware write_flash starts."""
        with self.db:
            seq_row = self.db.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM flash_tx"
            ).fetchone()
            seq = int(seq_row[0]) if seq_row else 1
            self.db.execute(
                "INSERT INTO flash_tx "
                "(tx_id, device_id, target_chip, project_id, job_id, operation, "
                "rollback_lkg_id, rollback_sha256, rollback_kind, "
                "attempted_build_id, attempted_sha256, phase, error_code, sequence) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
                (
                    tx_id,
                    device_id,
                    target_chip,
                    project_id,
                    job_id,
                    operation,
                    rollback_lkg_id,
                    rollback_sha256,
                    rollback_kind,
                    attempted_build_id,
                    attempted_sha256,
                    phase,
                    seq,
                ),
            )
        row = self.db.execute("SELECT * FROM flash_tx WHERE tx_id=?", (tx_id,)).fetchone()
        assert row is not None
        return dict(row)

    def begin_flash_tx_detached(
        self,
        *,
        tx_id: str,
        device_id: str,
        job_id: str,
        operation: str,
        rollback_lkg_id: str | None,
        rollback_sha256: str | None,
        rollback_kind: str | None,
        attempted_build_id: str | None,
        attempted_sha256: str | None,
        target_chip: str = "esp32s3",
        project_id: str = "",
        phase: str = "writing",
    ) -> None:
        """Thread-safe WAL persistence callable from the flash worker thread."""
        conn = sqlite3.connect(self.path, timeout=5.0)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM flash_tx"
                ).fetchone()
                seq = int(seq_row[0]) if seq_row else 1
                conn.execute(
                    "INSERT OR REPLACE INTO flash_tx "
                    "(tx_id, device_id, target_chip, project_id, job_id, operation, "
                    "rollback_lkg_id, rollback_sha256, rollback_kind, "
                    "attempted_build_id, attempted_sha256, phase, error_code, sequence) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
                    (
                        tx_id,
                        device_id,
                        target_chip,
                        project_id,
                        job_id,
                        operation,
                        rollback_lkg_id,
                        rollback_sha256,
                        rollback_kind,
                        attempted_build_id,
                        attempted_sha256,
                        phase,
                        seq,
                    ),
                )
        finally:
            conn.close()

    def update_flash_tx_detached(
        self, tx_id: str, phase: str, *, error_code: str | None = None
    ) -> None:
        """Thread-safe WAL phase update callable from the flash worker thread."""
        conn = sqlite3.connect(self.path, timeout=5.0)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                conn.execute(
                    "UPDATE flash_tx SET phase=?, error_code=?, "
                    "updated=CURRENT_TIMESTAMP WHERE tx_id=?",
                    (phase, error_code, tx_id),
                )
        finally:
            conn.close()

    def update_flash_tx(
        self, tx_id: str, phase: str, *, error_code: str | None = None
    ) -> dict[str, Any] | None:
        with self.db:
            self.db.execute(
                "UPDATE flash_tx SET phase=?, error_code=?, "
                "updated=CURRENT_TIMESTAMP WHERE tx_id=?",
                (phase, error_code, tx_id),
            )
        row = self.db.execute("SELECT * FROM flash_tx WHERE tx_id=?", (tx_id,)).fetchone()
        return dict(row) if row else None

    def latest_flash_tx(
        self,
        device_id: str,
        *,
        target_chip: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["device_id=?"]
        params: list[Any] = [device_id]
        if target_chip is not None:
            clauses.append("target_chip=?")
            params.append(target_chip)
        if project_id is not None:
            clauses.append("project_id=?")
            params.append(project_id)
        row = self.db.execute(
            f"SELECT * FROM flash_tx WHERE {' AND '.join(clauses)} ORDER BY sequence DESC LIMIT 1",
            tuple(params),
        ).fetchone()
        return dict(row) if row else None

    def dirty_flash_tx(
        self,
        device_id: str,
        *,
        target_chip: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any] | None:
        tx = self.latest_flash_tx(device_id, target_chip=target_chip, project_id=project_id)
        if tx is None:
            return None
        if tx["phase"] in ("writing", "readback_failed", "boot_failed", "rolling_back"):
            return tx
        return None

    def rollback_state(
        self,
        device_id: str,
        *,
        target_chip: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Structured rollback/recovery summary (never requires client-supplied hashes)."""
        dirty = self.dirty_flash_tx(device_id, target_chip=target_chip, project_id=project_id)
        current = self.firmware_current(device_id)
        lkg_id = (dirty["rollback_lkg_id"] if dirty and dirty["rollback_lkg_id"] else None) or (
            current["receipt"] if current else None
        )
        rollback_sha = dirty["rollback_sha256"] if dirty and dirty["rollback_sha256"] else lkg_id
        rollback_kind = (
            dirty["rollback_kind"]
            if dirty and dirty["rollback_kind"]
            else (current["kind"] if current else None)
        )
        return {
            "device_id": device_id,
            "device_flash_state": "dirty" if dirty is not None else "clean",
            "tx_id": dirty["tx_id"] if dirty else None,
            "failed_stage": dirty["phase"] if dirty else None,
            "error_code": dirty["error_code"] if dirty else None,
            "rollback": {
                "available": lkg_id is not None,
                "lkg_id": lkg_id,
                "firmware_sha256": rollback_sha,
                "kind": rollback_kind,
            },
        }

    def finish_firmware(
        self,
        job_id: str,
        result: str,
        promotion: dict[str, str] | None,
        guard: Callable[[], bool],
        summary: dict[str, Any] | None = None,
        principal: str | None = None,
    ) -> None:
        """One durable commit: only a fully validated result can select a receipt."""
        try:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT state,plan_hash FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None or row[0] != "running" or guard() is not True:
                raise ValueError("firmware_final_commit_not_authorized")
            self.db.execute(
                "UPDATE jobs SET state='succeeded',result=?,finished=CURRENT_TIMESTAMP WHERE id=?",
                (result, job_id),
            )
            if summary is not None:
                payload = json.dumps(summary, sort_keys=True, separators=(",", ":"))
                if principal is None or len(payload.encode()) > 4096:
                    raise ValueError("firmware_summary_invalid")
                self.db.execute(
                    "INSERT INTO firmware_job_summaries VALUES (?,?,?)",
                    (job_id, principal, payload),
                )
            if promotion is not None:
                # One device-wide write sequence, committed with the LKG selection.
                self.db.execute("UPDATE device_writes SET seq=seq+1 WHERE id=1")
                self.db.execute(
                    "INSERT OR IGNORE INTO firmware_lkg_history VALUES (?,?,?,?,?,?)",
                    (
                        promotion["receipt"],
                        promotion["device_id"],
                        promotion["principal"],
                        promotion["kind"],
                        promotion["baseline"],
                        job_id,
                    ),
                )
                self.db.execute(
                    "INSERT INTO firmware_lkg VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(device_id) DO UPDATE SET principal=excluded.principal, "
                    "receipt=excluded.receipt,kind=excluded.kind,baseline=excluded.baseline, "
                    "completed_job=excluded.completed_job",
                    (
                        promotion["device_id"],
                        promotion["principal"],
                        promotion["receipt"],
                        promotion["kind"],
                        promotion["baseline"],
                        job_id,
                    ),
                )
                if promotion.get("tx_id"):
                    final_phase = promotion.get("tx_phase", "verified")
                    self.db.execute(
                        "UPDATE flash_tx SET phase=?, error_code=NULL, updated=CURRENT_TIMESTAMP "
                        "WHERE tx_id=?",
                        (final_phase, promotion["tx_id"]),
                    )
            if guard() is not True:
                raise ValueError("firmware_final_commit_not_authorized")
            final = self.db.execute(
                "SELECT state,plan_hash,result FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if (
                final is None
                or final["state"] != "succeeded"
                or final["plan_hash"] != row["plan_hash"]
                or final["result"] != result
            ):
                raise ValueError("firmware_final_commit_not_authorized")
            self.db.commit()
            self._console_state(job_id, "succeeded")
        except BaseException:
            self.db.rollback()
            raise

    def device_write_seq(self) -> int:
        return int(self.db.execute("SELECT seq FROM device_writes WHERE id=1").fetchone()[0])

    def set_stage(self, job_id: str, stage: str) -> None:
        self.db.execute("UPDATE jobs SET stage=? WHERE id=?", (stage, job_id))
        self.db.commit()

    def counts(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT state, count(*) FROM jobs GROUP BY state").fetchall())

    def close(self) -> None:
        self.db.close()

    def record_count(self, table: str) -> int:
        if table not in ("jobs", "plans", "work_sessions", "device_requests"):
            raise ValueError("invalid_table")
        return int(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def put_work_session(
        self,
        session_id: str,
        epoch: str,
        owner: str,
        principal_id: str,
        scopes: frozenset[str],
    ) -> None:
        # Capabilities and their verifiers are deliberately never persisted.
        self.db.execute(
            """INSERT INTO work_sessions(id,epoch,owner,principal_id,scopes,state)
            VALUES(?,?,?,?,?,'open')""",
            (session_id, epoch, owner, principal_id, json.dumps(sorted(scopes))),
        )
        self.db.commit()

    def set_work_session(self, session_id: str, state: str, reason: str) -> None:
        self.db.execute(
            "UPDATE work_sessions SET state=?,reason=? WHERE id=?",
            (state, reason, session_id),
        )
        self.db.commit()

    def put_request(
        self,
        request_id: str,
        session_id: str | None,
        lease_seconds: int,
        *,
        state: str = "waiting",
        lease_id: str | None = None,
    ) -> None:
        self.db.execute(
            """INSERT INTO device_requests(id,session_id,lease_seconds,state,lease_id)
            VALUES(?,?,?,?,?)""",
            (request_id, session_id, lease_seconds, state, lease_id),
        )
        self.db.commit()

    def set_request(
        self,
        request_id: str,
        state: str,
        reason: str | None = None,
        *,
        lease_id: str | None = None,
    ) -> None:
        terminal = state not in ("waiting", "owning")
        self.db.execute(
            """UPDATE device_requests SET state=?,reason=?,lease_id=COALESCE(?,lease_id),
            finished=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END WHERE id=?""",
            (state, reason, lease_id, terminal, request_id),
        )
        self.db.commit()

    def request(self, request_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM device_requests WHERE id=?", (request_id,)).fetchone()
        return dict(row) if row else None

    def recovery_requests(self, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid_recovery_limit")
        rows = self.db.execute(
            """SELECT * FROM device_requests WHERE state='needs_review' AND reviewed=0
            ORDER BY created,id LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def write_probe(self) -> bool:
        """Take and roll back a write lock; nothing is written. False if unavailable."""
        if self.db.in_transaction:
            return False
        try:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("SELECT 1 FROM jobs LIMIT 1").fetchall()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            return False
        self.db.rollback()
        return True

    def running_job_ids(self, limit: int = 16) -> list[str]:
        rows = self.db.execute(
            "SELECT id FROM jobs WHERE state='running' ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
        return [row[0] for row in rows]

    def acknowledge_request(self, request_id: str) -> bool:
        """Set only `reviewed` on an unreviewed needs_review device request.

        Guarded in SQL like `JobLedger.mark_reviewed`: never changes state or reason,
        and the rowcount says whether this call acknowledged it.
        """
        cursor = self.db.execute(
            "UPDATE device_requests SET reviewed=1 "
            "WHERE id=? AND state='needs_review' AND reviewed=0",
            (request_id,),
        )
        written = cursor.rowcount == 1
        self.db.commit()
        return written

    def review_request(self, request_id: str) -> None:
        # Only the offline operator may call this after acquiring the state lock.
        request = self.request(request_id)
        if not request or request["state"] != "needs_review":
            raise ValueError("request_does_not_need_review")
        self.db.execute("UPDATE device_requests SET reviewed=1 WHERE id=?", (request_id,))
        self.db.commit()

    def archive_rows(
        self,
        destination: Path,
        selection: Mapping[str, Iterable[str]],
        info: Mapping[str, str],
    ) -> dict[str, int]:
        """Offline only, under the state lock: copy selected rows out, verify, then delete.

        The copy commits to a new SQLite file first and is re-read through its own
        connection before one live transaction deletes exactly the copied rows.
        A failure before that commit leaves the live store unchanged.
        """
        if destination.exists() or self.db.in_transaction:
            raise ValueError("history_archive_unavailable")
        self.db.execute(
            "CREATE TEMP TABLE IF NOT EXISTS archive_keys"
            "(kind TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(kind,key))"
        )
        self.db.execute("DELETE FROM temp.archive_keys")
        for kind, keys in selection.items():
            if kind not in ARCHIVE_KINDS:
                raise ValueError("history_archive_unavailable")
            self.db.executemany(
                "INSERT OR IGNORE INTO temp.archive_keys VALUES(?,?)",
                ((kind, key) for key in keys),
            )
        self.db.commit()
        self.db.execute("ATTACH DATABASE ? AS archive", (str(destination),))
        try:
            self.db.execute("PRAGMA archive.journal_mode=DELETE")
            self.db.execute("PRAGMA archive.synchronous=FULL")
            expected: dict[str, int] = {}
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("CREATE TABLE archive.archive_info(key TEXT PRIMARY KEY, value)")
                self.db.executemany(
                    "INSERT INTO archive.archive_info VALUES(?,?)", sorted(info.items())
                )
                for table, column, kind in ARCHIVE_TABLES:
                    where = f"{column} IN (SELECT key FROM temp.archive_keys WHERE kind='{kind}')"
                    self.db.execute(
                        f"CREATE TABLE archive.{table} AS SELECT * FROM main.{table} WHERE {where}"
                    )
                    expected[table] = int(
                        self.db.execute(
                            f"SELECT count(*) FROM main.{table} WHERE {where}"
                        ).fetchone()[0]
                    )
        finally:
            self.db.execute("DETACH DATABASE archive")
        check = sqlite3.connect(destination.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or any(
                int(check.execute(f"SELECT count(*) FROM {table}").fetchone()[0]) != expected[table]
                for table, _, _ in ARCHIVE_TABLES
            ):
                raise ValueError("history_archive_verification_failed")
        finally:
            check.close()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for table, column, kind in ARCHIVE_TABLES:
                deleted = self.db.execute(
                    f"DELETE FROM main.{table} WHERE {column} IN "
                    "(SELECT key FROM temp.archive_keys WHERE kind=?)",
                    (kind,),
                ).rowcount
                if deleted != expected[table]:
                    raise ValueError("history_archive_verification_failed")
        self.db.execute("DROP TABLE temp.archive_keys")
        self.db.commit()
        return {table: count for table, count in expected.items() if count}

    def firmware_summary(self, job_id: str, principal: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT payload FROM firmware_job_summaries WHERE job_id=? AND principal=?",
            (job_id, principal),
        ).fetchone()
        return json.loads(row[0]) if row is not None else None
