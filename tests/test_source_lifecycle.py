"""Isolated real-filesystem/SQLite cache lifecycle, without SDK, USB or downloads."""

import contextlib
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from esp_device_broker.firmware_source import FirmwareSource
from esp_device_broker.source_payloads import _reclaim
from esp_device_broker.source_resources import resource_report
from esp_device_broker.source_retention import retention_evidence
from esp_device_broker.source_snapshot import (
    SourceError,
    SourceSnapshots,
    canonical,
    digest,
    file_receipt,
    tree_hash,
)
from esp_device_broker.store import Store


class CacheFixture:
    def setup_cache(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        registration = SimpleNamespace(
            cache_root=self.root / "cache",
            github_repository="fixture/project",
            submodule_repositories=[],
            model_dump_json=lambda **_: '{"repository":"fixture/project"}',
        )
        self.settings = SimpleNamespace(
            state_dir=self.root / "state",
            build_projects={
                "fixture": SimpleNamespace(
                    project_dir=self.root / "worktree",
                    build_root=self.root / "build",
                    source_repository=registration,
                )
            },
        )
        self.store = Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.db.close)
        self.snapshots = SourceSnapshots(self.settings)
        self.snapshots.retention = self.evidence
        self.downloads = 0

        def fetch(archives, repository, commit, destination, **kwargs):
            self.downloads += 1
            destination.mkdir(mode=0o700)
            data = ("project " + commit).encode()
            (destination / "CMakeLists.txt").write_bytes(data)
            files = {"CMakeLists.txt": file_receipt(data, "100644")}
            return files, {
                "tree_sha1": tree_hash(files),
                "archive_sha256": digest(data),
                "source_sha256": digest(canonical(files)),
            }

        self.archives = patch("esp_device_broker.source_snapshot.RepositoryArchives.fetch", fetch)
        self.archives.start()
        self.addCleanup(self.archives.stop)

    def evidence(self):
        return retention_evidence(self.store, "fixture", "owner", "epoch")

    def plan(self, number, job=None, principal="owner"):
        return self.snapshots.prepare("fixture", f"{number:040x}", principal) | {
            "job_id": job or f"source-{number}",
            "test": "firmware_fetch_source",
            "broker_epoch": "epoch",
        }

    def add(self, plan, state=None, diagnostic=None):
        key = digest(canonical(plan))
        self.store.put_plan(key, plan)
        if state is not None:
            self.store.add_job(plan["job_id"], key)
            self.store.set_job(plan["job_id"], state, diagnostic=diagnostic)
        return key

    def fetch(self, number, job=None, principal="owner", commit=True, live=lambda: True):
        plan = self.plan(number, job, principal)
        self.add(plan, "running")
        self.snapshots.publication = lambda receipt: self.store.record_source_publication(
            receipt, plan["job_id"], "fixture", principal
        )
        result = self.snapshots.fetch(plan, live, lambda _: None)
        if commit:
            self.store.set_job(plan["job_id"], "succeeded", diagnostic={"source": result})
        return result

    def fill(self, count=16):
        return [self.fetch(number) for number in range(1, count + 1)]

    def payload(self, result):
        return self.root / "cache" / result["source_receipt"] / "source"


class SourceLifecycleTests(CacheFixture, unittest.TestCase):
    def setUp(self):
        self.setup_cache()

    def rotating(self, evidence_snapshots=3):
        """One resident payload slot and a small receipt budget."""
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1)
        )
        for module in ("source_snapshot", "source_payloads"):
            stack.enter_context(
                patch(f"esp_device_broker.{module}.EVIDENCE_SNAPSHOTS", evidence_snapshots)
            )

    def receipt_dirs(self):
        return {item.name for item in (self.root / "cache").iterdir() if len(item.name) == 64}

    def test_full_receipt_evidence_retires_the_oldest_receipt_only_entry(self):
        self.rotating()
        first = self.fill(3)
        self.assertEqual(self.snapshots.usage("fixture")["evidence_snapshots"], 3)
        self.fetch(4)
        remaining = self.receipt_dirs()
        self.assertNotIn(first[0]["source_receipt"], remaining)
        self.assertIn(first[1]["source_receipt"], remaining)
        self.assertEqual(self.snapshots.usage("fixture")["evidence_snapshots"], 3)
        self.fetch(5)
        self.assertNotIn(first[1]["source_receipt"], self.receipt_dirs())
        with self.assertRaisesRegex(SourceError, "source_snapshot_unavailable"):
            self.snapshots.resolve("fixture", first[0]["source_receipt"], "owner")

    def test_rotation_skips_protected_receipts_and_keeps_job_evidence(self):
        self.rotating()
        first = self.fill(3)
        self.add(
            {
                "job_id": "build-0",
                "test": "firmware_build",
                "broker_epoch": "epoch",
                "project_id": "fixture",
                "build_principal": "owner",
                "source_receipt": first[0]["source_receipt"],
            },
            "running",
        )
        self.fetch(4)
        remaining = self.receipt_dirs()
        self.assertIn(first[0]["source_receipt"], remaining)
        self.assertNotIn(first[1]["source_receipt"], remaining)
        self.assertEqual(self.store.job("source-2")["state"], "succeeded")

    def test_nothing_is_rotated_when_every_receipt_only_entry_is_protected(self):
        self.rotating()
        first = self.fill(3)
        for index in range(2):
            self.add(
                {
                    "job_id": f"build-{index}",
                    "test": "firmware_build",
                    "broker_epoch": "epoch",
                    "project_id": "fixture",
                    "build_principal": "owner",
                    "source_receipt": first[index]["source_receipt"],
                },
                "running",
            )
        before = self.receipt_dirs()
        with self.assertRaisesRegex(SourceError, "source_cache_evidence_full"):
            self.fetch(4)
        self.assertEqual(self.receipt_dirs(), before)

    def test_incomplete_reference_evidence_never_rotates(self):
        self.rotating()
        self.fill(3)
        before = self.receipt_dirs()
        with (
            patch.object(
                self.snapshots, "retention", lambda: self.evidence() | {"complete": False}
            ),
            self.assertRaisesRegex(SourceError, "source_cache_references_incomplete"),
        ):
            self.fetch(4)
        self.assertEqual(self.receipt_dirs(), before)

    def test_explicit_refetch_restores_original_receipt_and_authority(self):
        original = self.fill()
        self.fetch(17)
        old = next(item for item in original if not self.payload(item).exists())
        with self.assertRaisesRegex(SourceError, "source_snapshot_evicted_fetch_required"):
            self.snapshots.resolve("fixture", old["source_receipt"], "owner")
        result = self.fetch(int(old["commit"], 16), "restore-explicit")
        self.assertEqual(result["source_receipt"], old["source_receipt"])
        self.assertEqual(self.snapshots.usage("fixture")["evidence_snapshots"], 17)
        FirmwareSource(self.settings, lambda: self.store).authorize_receipt(
            "fixture", old["source_receipt"], "owner"
        )

    def test_current_unexecuted_legacy_plan_and_active_job_protected_terminal_released(self):
        first = self.fill(3)
        for index, state in ((0, None), (1, "running"), (2, "succeeded")):
            self.add(
                {
                    "job_id": f"build-{index}",
                    "test": "firmware_build",
                    "broker_epoch": "epoch",
                    "project_id": "fixture",
                    "build_principal": "owner",
                    "source_receipt": first[index]["source_receipt"],
                },
                state,
            )
        policy = self.evidence()
        self.assertIn(first[0]["source_receipt"], policy["protected"])
        self.assertIn(first[1]["source_receipt"], policy["protected"])
        self.assertNotIn(first[2]["source_receipt"], policy["protected"])
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=3):
            self.fetch(4)
        self.assertTrue(self.payload(first[0]).exists())
        self.assertTrue(self.payload(first[1]).exists())
        self.assertFalse(self.payload(first[2]).exists())

    def test_expired_plan_old_epoch_release_and_queued_job_keeps_pin(self):
        first = self.fill(3)
        for index in range(3):
            self.add(
                {
                    "job_id": f"plan-{index}",
                    "project_id": "fixture",
                    "test": "firmware_build",
                    "build_principal": "owner",
                    "source_receipt": first[index]["source_receipt"],
                    "broker_epoch": "old" if index == 1 else "epoch",
                    "source_plan_deadline": time.monotonic() - 1,
                },
                "queued" if index == 2 else None,
            )
        policy = self.evidence()
        self.assertNotIn(first[0]["source_receipt"], policy["protected"])
        self.assertNotIn(first[1]["source_receipt"], policy["protected"])
        self.assertIn(first[2]["source_receipt"], policy["protected"])

    def test_history_provenance_current_lkg_and_unfinished_flash_are_distinct(self):
        first = self.fill(2)
        for index in range(2):
            self.add(
                {
                    "job_id": f"build-{index}",
                    "test": "firmware_build",
                    "project_id": "fixture",
                    "build_principal": "owner",
                    "source_receipt": first[index]["source_receipt"],
                },
                "succeeded",
            )
            self.add(
                {
                    "job_id": f"flash-{index}",
                    "test": "firmware_flash",
                    "flash_principal": "owner",
                    "build_job_id": f"build-{index}",
                },
                "succeeded" if index == 0 else "running",
            )
        self.store.db.execute(
            "INSERT INTO firmware_lkg_history VALUES(?,?,?,?,?,?)",
            ("bundle", "device", "owner", "artifact_bundle", "base", "flash-0"),
        )
        self.store.db.execute(
            "INSERT INTO firmware_lkg VALUES(?,?,?,?,?,?)",
            ("device", "owner", "bundle", "artifact_bundle", "base", "restored"),
        )
        policy = self.evidence()
        self.assertTrue(policy["complete"])
        self.assertIn("current_lkg_evidence", policy["protected"][first[0]["source_receipt"]])
        self.assertNotIn(
            "recovery_history_evidence", policy["protected"][first[0]["source_receipt"]]
        )
        self.assertIn("recovery_history_evidence", policy["provenance"][first[0]["source_receipt"]])
        self.assertIn(
            "executable_firmware_operation", policy["protected"][first[1]["source_receipt"]]
        )

    def test_other_principals_referenced_payload_is_still_protected(self):
        first = self.fetch(1, principal="other")
        self.add(
            {
                "job_id": "build-other",
                "test": "firmware_build",
                "broker_epoch": "epoch",
                "project_id": "fixture",
                "build_principal": "other",
                "source_receipt": first["source_receipt"],
            },
            "running",
        )
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_cache_protected"):
                self.fetch(2)
        self.assertTrue(self.payload(first).exists())
        self.assertEqual(self.downloads, 1)

    def test_same_commit_of_another_principal_is_not_reused_across_owners(self):
        first = self.fetch(1, principal="other")
        second = self.fetch(1, job="source-1-owner")
        self.assertNotEqual(first["source_receipt"], second["source_receipt"])
        self.assertEqual(self.downloads, 2)

    def test_report_aggregates_other_principals_without_exposing_them(self):
        self.fetch(1, principal="other")
        self.fetch(2)
        report = resource_report(
            self.store, "fixture", "owner", self.snapshots.inventory("fixture"), epoch="epoch"
        )
        self.assertEqual(len(report["owned_snapshots"]), 1)
        self.assertEqual(report["other_or_unclassified_snapshots"], 1)
        self.assertEqual(report["reclamation_candidate_payloads"], 2)
        self.assertEqual(report["capacity_scope"], "project_shared_all_principals")

    def test_reference_truncation_unresolved_recovery_fail_closed(self):
        first = self.fetch(1)
        with patch("esp_device_broker.source_retention.REFERENCE_LIMIT", 0):
            with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
                with self.assertRaisesRegex(SourceError, "source_cache_references_incomplete"):
                    self.fetch(2)
        self.assertTrue(self.payload(first).exists())
        self.store.db.execute(
            "INSERT INTO firmware_lkg VALUES(?,?,?,?,?,?)",
            ("device", "owner", "bundle", "artifact_bundle", "base", "missing"),
        )
        self.assertFalse(self.evidence()["complete"])

    def test_changed_plan_digest_disables_reclamation(self):
        first = self.fetch(1)
        self.store.db.execute("UPDATE plans SET payload='{}'")
        self.assertFalse(self.evidence()["complete"])
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_cache_references_incomplete"):
                self.fetch(2)
        self.assertTrue(self.payload(first).exists())

    def test_published_without_durable_success_is_neither_reused_nor_reclaimed(self):
        first = self.fetch(1, commit=False)
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_cache_protected"):
                self.fetch(1, "repeat")
        self.assertTrue(self.payload(first).exists())
        with self.assertRaisesRegex(SourceError, "successful_owned_source_fetch_required"):
            FirmwareSource(self.settings, lambda: self.store).authorize_receipt(
                "fixture", first["source_receipt"], "owner"
            )

    def test_restart_recovers_interrupted_reclamation_preserving_receipt(self):
        first = self.fetch(1)
        receipt = first["source_receipt"]
        value = self.snapshots.resolve("fixture", receipt, "owner")[1]
        raw = self.payload(first).parent.joinpath("receipt.json").read_bytes()
        with patch(
            "esp_device_broker.source_payloads.shutil.rmtree", side_effect=OSError("synthetic")
        ):
            with self.assertRaisesRegex(SourceError, "source_cleanup_unconfirmed"):
                _reclaim(self.snapshots, self.plan(2), receipt, value, lambda: True)
        self.assertTrue(self.snapshots.uncertain)
        self.snapshots = SourceSnapshots(self.settings)
        self.snapshots.retention = self.evidence
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            self.fetch(2)
        self.assertEqual(self.payload(first).parent.joinpath("receipt.json").read_bytes(), raw)
        self.assertFalse((self.payload(first).parent / "reclaiming").exists())

    def test_cancel_before_reclaim_keeps_payload(self):
        first = self.fetch(1)
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_fetch_interrupted"):
                self.fetch(2, live=lambda: False)
        self.assertTrue(self.payload(first).exists())

    def test_terminal_failed_publication_reclaimed_but_never_reused(self):
        first = self.fetch(1, commit=False)
        self.store.set_job("source-1", "failed", "synthetic_final_failure")
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            second = self.fetch(1, "retry")
        self.assertNotEqual(first["source_receipt"], second["source_receipt"])
        self.assertFalse(self.payload(first).exists())
        self.assertEqual(self.downloads, 2)
        self.assertTrue((self.payload(first).parent / "receipt.json").exists())

    def test_failed_publication_without_durable_intent_is_unknown_and_preserved(self):
        with patch.object(self.store, "record_source_publication", lambda *args: None):
            first = self.fetch(1, commit=False)
        self.store.set_job("source-1", "failed", "synthetic_failure")
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_cache_protected"):
                self.fetch(2)
        self.assertTrue(self.payload(first).exists())

    def test_publication_ledger_failure_publishes_nothing_and_latches_uncertainty(self):
        with patch.object(
            self.store, "record_source_publication", side_effect=OSError("synthetic")
        ):
            with self.assertRaisesRegex(SourceError, "source_cleanup_unconfirmed"):
                self.fetch(1)
        self.assertTrue(self.snapshots.uncertain)
        self.assertEqual(self.snapshots.usage("fixture")["snapshots"], 0)
        self.assertEqual(list((self.root / "cache").rglob("receipt.json")), [])

    def test_publish_rename_failure_reports_a_local_failure_not_a_rate_limit(self):
        original = Path.rename
        stages = []

        def refuse(path, target):
            if path.name.startswith("pending-"):
                error = PermissionError(13, "synthetic secret path")
                error.winerror = 5  # type: ignore[attr-defined]
                raise error
            return original(path, target)

        plan = self.plan(1)
        self.add(plan, "running")
        self.snapshots.publication = lambda receipt: self.store.record_source_publication(
            receipt, plan["job_id"], "fixture", "owner"
        )
        with patch.object(Path, "rename", refuse):
            with self.assertRaises(SourceError) as caught:
                self.snapshots.fetch(plan, lambda: True, stages.append)
        failure = caught.exception
        self.assertEqual(failure.code, "source_fetch_failed")
        self.assertEqual(stages[-1], "source_publish")
        self.assertEqual(
            failure.log_detail,
            "error: local failure (not a github rate limit): "
            "stage=source_publish kind=PermissionError errno=13 winerror=5",
        )
        self.assertNotIn("secret", failure.log_detail + str(failure.public()))
        self.assertIn("not a GitHub rate limit", failure.public()["explanation"])

    def test_two_real_fetches_cannot_download_or_reserve_concurrently(self):
        entered, release = threading.Event(), threading.Event()
        original = self.snapshots.__class__
        from esp_device_broker.source_snapshot import RepositoryArchives

        fetch = RepositoryArchives.fetch
        results, errors = [], []
        plan = self.plan(1)
        snapshots = original(self.settings)

        def delayed(archives, *args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise SourceError("source_fetch_interrupted")
            return fetch(archives, *args, **kwargs)

        def first():
            try:
                results.append(snapshots.fetch(plan, lambda: True, lambda _: None))
            except Exception as failure:
                errors.append(failure)

        with patch.object(RepositoryArchives, "fetch", delayed):
            thread = threading.Thread(target=first)
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                with self.assertRaisesRegex(SourceError, "source_fetch_busy"):
                    original(self.settings).fetch(self.plan(2), lambda: True, lambda _: None)
            finally:
                release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(self.downloads, 1)
        self.assertEqual(snapshots.usage("fixture")["snapshots"], 1)

    def test_terminal_reservation_reconciled_on_restart_active_and_unknown_preserved(self):
        plan = self.plan(1)
        self.add(plan, "failed")
        root = self.root / "cache"
        root.mkdir(mode=0o700)
        pending = root / ("pending-" + "a" * 32)
        pending.mkdir()
        (pending / "reservation.json").write_bytes(
            canonical(
                {
                    "job_id": plan["job_id"],
                    "project_id": "fixture",
                    "principal": "owner",
                    "registration_sha256": plan["source_registration_sha256"],
                }
            )
        )
        (pending / "source").mkdir()
        (pending / "source" / "partial.c").write_text("interrupted")
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            self.fetch(2)
        self.assertFalse(pending.exists())
        unknown = root / ("pending-" + "b" * 32)
        unknown.mkdir()
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_cache_protected"):
                self.fetch(3)
        self.assertTrue(unknown.exists())

    def test_alternate_plans_for_used_job_do_not_pin_or_replace_recovery_origin(self):
        first, second = self.fill(2)
        base = {
            "job_id": "build",
            "test": "firmware_build",
            "project_id": "fixture",
            "build_principal": "owner",
            "broker_epoch": "epoch",
        }
        self.add(base | {"source_receipt": first["source_receipt"]}, "succeeded")
        self.add(base | {"source_receipt": second["source_receipt"]})
        self.assertNotIn(second["source_receipt"], self.evidence()["protected"])
        self.add(
            {"job_id": "flash", "flash_principal": "owner", "build_job_id": "build"}, "running"
        )
        self.assertIn(first["source_receipt"], self.evidence()["protected"])
        self.assertNotIn(second["source_receipt"], self.evidence()["protected"])

    def test_unknown_hex_directory_not_deleted_when_known_payload_can_free_space(self):
        first = self.fetch(1)
        unknown = self.root / "cache" / ("f" * 64)
        unknown.mkdir()
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=2):
            self.fetch(2)
        self.assertTrue(unknown.exists())
        self.assertFalse(self.payload(first).exists())

    def test_hardlinked_payload_rejected_without_touching_external_file(self):
        first = self.fetch(1)
        data = self.payload(first) / "CMakeLists.txt"
        outside = self.root / "external"
        try:
            os.link(data, outside)
        except OSError:
            self.skipTest("hardlinks unavailable")
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_linked_path_rejected"):
                self.fetch(2)
        self.assertTrue(data.exists())
        self.assertEqual(data.read_bytes(), outside.read_bytes())

    def stages_of(self, number, job):
        stages = []
        plan = self.plan(number, job)
        self.add(plan, "running")
        self.snapshots.publication = lambda receipt: self.store.record_source_publication(
            receipt, plan["job_id"], "fixture", "owner"
        )
        self.snapshots.fetch(plan, lambda: True, stages.append)
        return stages

    def test_unreferenced_payload_with_changed_content_is_healed_during_eviction(self):
        first = self.fetch(1)
        (self.payload(first) / "extra").write_text("stray bytecode")
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            stages = self.stages_of(2, "source-2")
        self.assertIn("source_reclaim_corrupt_payload", stages)
        self.assertNotIn("source_reclaim_unreferenced_payload", stages)
        self.assertFalse(self.payload(first).exists())
        # Only the payload went; the receipt stays as evidence for a later restore.
        self.assertTrue((self.root / "cache" / first["source_receipt"] / "receipt.json").exists())

    def test_missing_and_modified_files_are_healed_the_same_way(self):
        first, second = self.fetch(1), self.fetch(2)
        (self.payload(first) / "CMakeLists.txt").write_bytes(b"x")
        (self.payload(second) / "CMakeLists.txt").unlink()
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=2):
            self.fetch(3)
            self.fetch(4)
        self.assertFalse(self.payload(first).exists() or self.payload(second).exists())

    def test_intact_payload_is_still_reclaimed_with_the_ordinary_stage(self):
        first = self.fetch(1)
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            stages = self.stages_of(2, "source-2")
        self.assertIn("source_reclaim_unreferenced_payload", stages)
        self.assertNotIn("source_reclaim_corrupt_payload", stages)
        self.assertFalse(self.payload(first).exists())

    def test_referenced_payload_with_changed_content_is_never_deleted(self):
        first = self.fetch(1)
        (self.payload(first) / "extra").write_text("unknown")
        self.add(
            {
                "job_id": "build-1",
                "test": "firmware_build",
                "broker_epoch": "epoch",
                "project_id": "fixture",
                "build_principal": "owner",
                "source_receipt": first["source_receipt"],
            },
            "running",
        )
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_cache_protected"):
                self.fetch(2)
        self.assertTrue((self.payload(first) / "extra").exists())

    def test_linked_or_unknown_entries_are_never_deleted_even_when_unreferenced(self):
        first = self.fetch(1)
        os.link(self.payload(first) / "CMakeLists.txt", self.payload(first) / "alias")
        with patch.dict("esp_device_broker.source_snapshot.LIMITS", cache_snapshots=1):
            with self.assertRaisesRegex(SourceError, "source_linked_path_rejected"):
                self.fetch(2)
        self.assertTrue((self.payload(first) / "alias").exists())

    def test_same_commit_with_changed_unreferenced_payload_is_restored_and_verified(self):
        first = self.fetch(1)
        (self.payload(first) / "extra").write_text("stray bytecode")
        stages = self.stages_of(1, "source-1-again")
        self.assertIn("source_reclaim_corrupt_payload", stages)
        self.assertEqual(self.downloads, 2)  # re-downloaded and checked against the old receipt
        self.assertFalse((self.payload(first) / "extra").exists())
        self.snapshots.resolve("fixture", first["source_receipt"], "owner")

    def test_same_commit_with_changed_referenced_payload_keeps_failing(self):
        first = self.fetch(1)
        (self.payload(first) / "extra").write_text("unknown")
        self.add(
            {
                "job_id": "build-1",
                "test": "firmware_build",
                "broker_epoch": "epoch",
                "project_id": "fixture",
                "build_principal": "owner",
                "source_receipt": first["source_receipt"],
            },
            "running",
        )
        with self.assertRaisesRegex(SourceError, "source_snapshot_changed"):
            self.fetch(1, job="source-1-again")
        self.assertTrue((self.payload(first) / "extra").exists())
        self.assertEqual(self.downloads, 1)

    def test_thread_and_other_process_cannot_enter_owned_cache(self):
        self.fetch(1)
        errors = []

        def contender():
            try:
                SourceSnapshots(self.settings).usage("fixture")
            except SourceError as failure:
                errors.append(failure.code)

        with self.snapshots.cache_guard("fixture"):
            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            script = (
                "from pathlib import Path; import sys; "
                "from esp_device_broker.source_cache_lock import CacheLock; "
                "lock=CacheLock(); "
                "\ntry:\n with lock.hold(Path(sys.argv[1]),Path(sys.argv[2]),write=False): pass"
                "\nexcept ValueError as e:\n print(str(e))"
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(self.root / "cache"),
                    str(self.settings.state_dir),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env=os.environ.copy(),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "source_fetch_busy")
        self.assertEqual(errors, ["source_fetch_busy"])
        self.snapshots.usage("fixture")

    def test_another_state_cannot_reclaim_shared_root(self):
        self.fetch(1)
        other = SimpleNamespace(
            state_dir=self.root / "other-state", build_projects=self.settings.build_projects
        )
        with self.assertRaisesRegex(SourceError, "source_cache_owner_conflict"):
            SourceSnapshots(other).usage("fixture")


class SourceLifecycleAsyncTests(CacheFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.setup_cache()

    async def test_real_worker_uses_resident_sqlite_and_reuses_durable_origin(self):
        resident_thread = threading.get_ident()

        def store():
            self.assertEqual(threading.get_ident(), resident_thread)
            return self.store

        manager = FirmwareSource(self.settings, store)
        stages = []
        for job in ("original", "reuse"):
            plan = self.plan(1, job)
            self.add(plan, "running")
            manager.begin()
            result = await manager.execute(plan, stages.append, lambda: True)
            manager.commit_success(plan, result, lambda: True)
            self.assertEqual(self.store.job(job)["state"], "succeeded")
        self.assertEqual(self.downloads, 1)
        self.assertIn("source_reuse_verified", stages)
        summary = self.store.job("reuse")["diagnostic"]["source"]
        manager.authorize_receipt("fixture", summary["source_receipt"], "owner")
        self.assertIsNone(manager.snapshots.retention)
        self.assertFalse(manager.active)


if __name__ == "__main__":
    unittest.main()
