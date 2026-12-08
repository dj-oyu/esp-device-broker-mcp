"""Tests for ROLLBACK-SPEC.md: Write-Ahead Flash Transactions and dirty restore."""

import hashlib
from pathlib import Path

import pytest
from test_flash_lifecycle import FakeDriver

from esp_device_broker.flash_lifecycle import (
    FlashFailure,
    FlashLifecycle,
    OperationPlan,
)
from esp_device_broker.flash_manifest import FlashBundle, FlashSegment
from esp_device_broker.store import Store

SHA_A = "a" * 64
SHA_B = "b" * 64


def test_inv1_and_inv3_wal_persists_rollback_hash_across_restart_and_clears_on_commit(
    tmp_path: Path,
):
    db_path = tmp_path / "broker.sqlite3"
    store = Store(db_path)

    # Seed verified LKG A
    store.put_plan("p-a", {"job_id": "job-a"})
    store.add_job("job-a", "p-a")
    store.set_job("job-a", "running")
    store.finish_firmware(
        "job-a",
        "firmware_flash_completed",
        {
            "device_id": "guition_p4",
            "principal": "owner",
            "receipt": SHA_A,
            "kind": "artifact_bundle",
            "baseline": "backup-0",
        },
        lambda: True,
    )
    assert store.rollback_state("guition_p4")["device_flash_state"] == "clean"
    assert store.rollback_state("guition_p4")["rollback"]["lkg_id"] == SHA_A

    # Write-ahead transaction recorded BEFORE flashing B, then post-flash readback fails
    store.begin_flash_tx_detached(
        tx_id="tx-job-b",
        device_id="guition_p4",
        job_id="job-b",
        operation="flash",
        rollback_lkg_id=SHA_A,
        rollback_sha256=SHA_A,
        rollback_kind="artifact_bundle",
        attempted_build_id="build-b",
        attempted_sha256=SHA_B,
        target_chip="esp32p4",
        project_id="p4-app",
        phase="writing",
    )
    store.update_flash_tx_detached(
        "tx-job-b", "readback_failed", error_code="flash_readback_mismatch"
    )
    store.close()

    # Reopen SQLite (simulating broker crash & restart): rollback target is NEVER lost!
    reopened = Store(db_path)
    state = reopened.rollback_state("guition_p4")
    assert state["device_flash_state"] == "dirty"
    assert state["tx_id"] == "tx-job-b"
    assert state["failed_stage"] == "readback_failed"
    assert state["error_code"] == "flash_readback_mismatch"
    assert state["rollback"] == {
        "available": True,
        "lkg_id": SHA_A,
        "firmware_sha256": SHA_A,
        "kind": "artifact_bundle",
    }
    # LKG was NOT overwritten by failed flash B
    assert reopened.firmware_current("guition_p4")["receipt"] == SHA_A

    # Atomic rollback commit transitions flash_tx -> rolled_back and restores clean state
    reopened.put_plan("p-rb", {"job_id": "job-rb"})
    reopened.add_job("job-rb", "p-rb")
    reopened.set_job("job-rb", "running")
    reopened.begin_flash_tx_detached(
        tx_id="tx-job-rb",
        device_id="guition_p4",
        job_id="job-rb",
        operation="restore",
        rollback_lkg_id=SHA_A,
        rollback_sha256=SHA_A,
        rollback_kind="artifact_bundle",
        attempted_build_id=None,
        attempted_sha256=SHA_A,
        target_chip="esp32p4",
        project_id="p4-app",
        phase="rolling_back",
    )
    reopened.finish_firmware(
        "job-rb",
        "firmware_restore_completed",
        {
            "device_id": "guition_p4",
            "principal": "owner",
            "receipt": SHA_A,
            "kind": "artifact_bundle",
            "baseline": "backup-0",
            "tx_id": "tx-job-rb",
            "tx_phase": "rolled_back",
        },
        lambda: True,
    )
    assert reopened.rollback_state("guition_p4")["device_flash_state"] == "clean"
    reopened.close()


def test_inv2_dirty_restore_bypasses_partition_fence_after_failed_flash():
    driver = FakeDriver()
    driver.summary["elf_sha256_prefix"] = SHA_A[:9]
    table_offset = 0x1000
    app_offset = 0x1800
    lkg_table = b"GOOD_PART_TABLE!" + b"\x00" * 16
    lkg_app = b"GOOD_FIRMWARE_A!" + b"\x00" * 16
    lkg_bundle = FlashBundle(
        manifest_sha256=SHA_A,
        layout_sha256=SHA_A,
        flash_mode="dio",
        flash_size="8MB",
        flash_freq="80m",
        segments=(
            FlashSegment(
                offset=table_offset,
                name="partition_table.bin",
                size=len(lkg_table),
                sha256=hashlib.sha256(lkg_table).hexdigest(),
            ),
            FlashSegment(
                offset=app_offset,
                name="app.bin",
                size=len(lkg_app),
                sha256=hashlib.sha256(lkg_app).hexdigest(),
            ),
        ),
    )

    # Simulate dirty flash: chip currently holds broken firmware B bytes, NOT LKG A!
    driver.data[table_offset : table_offset + len(lkg_table)] = b"BROKEN_TABLE_B!!" + b"\xff" * 16
    driver.data[app_offset : app_offset + len(lkg_app)] = b"BROKEN_APP_B!!!!" + b"\xff" * 16

    plan = OperationPlan(
        "restore",
        "job-rb",
        "owner",
        "e1",
        "s1",
        "usb-1",
        len(driver.data),
        driver.security.device_sha256,
        SHA_A,
        None,
        SHA_A,
        "artifact_bundle",
    )

    # 1. Without dirty-restore bypass, strict partition fence deadlocks
    with pytest.raises(FlashFailure, match="lkg_restore_partition_changed_needs_review"):
        FlashLifecycle(driver).run(
            plan,
            plan.digest,
            live=lambda: True,
            reader_closed=lambda: True,
            stage=lambda _: None,
            recovery=(lkg_bundle, (lkg_table, lkg_app)),
            recovery_table_offset=table_offset,
            allow_dirty_restore=False,
        )

    # 2. With allow_dirty_restore=True (triggered by dirty flash_tx), on_before_write fires
    #    before hardware write, dirty chip fence is bypassed, and LKG A is cleanly restored!
    events: list[str] = []
    FlashLifecycle(driver).run(
        plan,
        plan.digest,
        live=lambda: True,
        reader_closed=lambda: True,
        stage=lambda name: events.append(f"stage:{name}"),
        recovery=(lkg_bundle, (lkg_table, lkg_app)),
        recovery_table_offset=table_offset,
        allow_dirty_restore=True,
        on_before_write=lambda: events.append("wal:begin"),
    )
    assert "wal:begin" in events
    assert events.index("wal:begin") < events.index("stage:flash_readback_verify")
    assert bytes(driver.data[table_offset : table_offset + len(lkg_table)]) == lkg_table
    assert bytes(driver.data[app_offset : app_offset + len(lkg_app)]) == lkg_app


def test_inv6_downloader_transactions_isolated_by_target_chip_and_project(tmp_path: Path):
    store = Store(tmp_path / "broker.sqlite3")
    store.begin_flash_tx(
        tx_id="tx-c6",
        device_id="ch340_downloader",
        job_id="j-c6",
        operation="flash",
        rollback_lkg_id="lkg-c6",
        rollback_sha256=SHA_A,
        rollback_kind="artifact_bundle",
        attempted_build_id="b-c6",
        attempted_sha256=SHA_B,
        target_chip="esp32c6",
        project_id="p4-c6-wifi",
        phase="readback_failed",
    )
    store.begin_flash_tx(
        tx_id="tx-s3",
        device_id="ch340_downloader",
        job_id="j-s3",
        operation="flash",
        rollback_lkg_id="lkg-s3",
        rollback_sha256=SHA_B,
        rollback_kind="artifact_bundle",
        attempted_build_id="b-s3",
        attempted_sha256=SHA_A,
        target_chip="esp32s3",
        project_id="s3-demo",
        phase="verified",
    )

    c6_state = store.rollback_state(
        "ch340_downloader", target_chip="esp32c6", project_id="p4-c6-wifi"
    )
    s3_state = store.rollback_state(
        "ch340_downloader", target_chip="esp32s3", project_id="s3-demo"
    )
    assert c6_state["device_flash_state"] == "dirty"
    assert c6_state["rollback"]["lkg_id"] == "lkg-c6"
    assert s3_state["device_flash_state"] == "clean"
    store.close()
