"""Tests for unified WorkSession + per-device exclusive leases (MultiDeviceLeaseManager)."""

import pytest

from esp_device_broker.broker_types import WorkSession
from esp_device_broker.lease_manager import MultiDeviceLeaseManager, Session


def test_one_work_session_holds_concurrent_leases_across_multiple_devices():
    busy = {"guition_p4": False, "ch340_downloader": False, "guition_s3": False}
    pool = MultiDeviceLeaseManager()
    for dev in busy:
        pool.register_device(dev, lambda d=dev: busy[d])

    work = WorkSession(
        resume_token="tok",
        id="ws-p4-c6",
        owner="remote_mcp",
        principal_id="owner",
        scopes=frozenset({"read", "control"}),
        deadline=1000.0,
    )

    p4_lease = pool.grant(
        Session(
            capability="cap-p4",
            id="lease-p4",
            owner="remote_mcp",
            deadline=100.0,
            principal_id="owner",
            work_session_id=work.id,
            device_id="guition_p4",
        )
    )
    c6_lease = pool.grant(
        Session(
            capability="cap-c6",
            id="lease-c6",
            owner="remote_mcp",
            deadline=100.0,
            principal_id="owner",
            work_session_id=work.id,
            device_id="ch340_downloader",
        )
    )

    held = pool.leases_for_work_session(work.id)
    assert set(held) == {"guition_p4", "ch340_downloader"}
    assert held["guition_p4"] is p4_lease
    assert held["ch340_downloader"] is c6_lease
    assert pool.current("guition_s3") is None


def test_close_work_session_releases_idle_devices_while_protecting_busy_device():
    busy = {"guition_p4": False, "ch340_downloader": True}
    pool = MultiDeviceLeaseManager()
    for dev in busy:
        pool.register_device(dev, lambda d=dev: busy[d])

    pool.grant(
        Session(
            capability="cap-p4",
            id="lease-p4",
            owner="remote_mcp",
            deadline=100.0,
            work_session_id="ws-1",
            device_id="guition_p4",
        )
    )
    pool.grant(
        Session(
            capability="cap-c6",
            id="lease-c6",
            owner="remote_mcp",
            deadline=100.0,
            work_session_id="ws-1",
            device_id="ch340_downloader",
        )
    )

    finalized: list[str] = []
    released, still_busy = pool.end_all_for_work_session(
        "ws-1", lambda s: finalized.append(s.device_id)
    )
    assert [s.device_id for s in released] == ["guition_p4"]
    assert finalized == ["guition_p4"]
    assert still_busy == ["ch340_downloader"]
    assert pool.current("guition_p4") is None
    assert pool.current("ch340_downloader") is not None

    # Once C6 flash finishes, releasing succeeds cleanly
    busy["ch340_downloader"] = False
    released2, still_busy2 = pool.end_all_for_work_session(
        "ws-1", lambda s: finalized.append(s.device_id)
    )
    assert [s.device_id for s in released2] == ["ch340_downloader"]
    assert still_busy2 == []
    assert pool.all_current() == {}


def test_revoke_work_session_revokes_all_device_leases_atomically():
    pool = MultiDeviceLeaseManager()
    pool.register_device("guition_p4", lambda: False)
    pool.register_device("ch340_downloader", lambda: False)
    pool.register_device("guition_s3", lambda: False)

    pool.grant(
        Session("c1", "l1", "remote_mcp", 500.0, work_session_id="ws-a", device_id="guition_p4")
    )
    pool.grant(
        Session(
            "c2", "l2", "remote_mcp", 500.0, work_session_id="ws-a", device_id="ch340_downloader"
        )
    )
    pool.grant(
        Session("c3", "l3", "local_cli", 500.0, work_session_id="ws-b", device_id="guition_s3")
    )

    revoked = pool.revoke_work_session("ws-a", until=10.0)
    assert {s.device_id for s in revoked} == {"guition_p4", "ch340_downloader"}
    assert all(s.revoked and s.deadline == 10.0 for s in revoked)
    # Other work session's device lease is untouched
    s3 = pool.current("guition_s3")
    assert s3 is not None and not s3.revoked and s3.deadline == 500.0


def test_duplicate_or_unknown_device_raises():
    pool = MultiDeviceLeaseManager()
    pool.register_device("guition_s3", lambda: False)
    with pytest.raises(ValueError, match="device_already_registered"):
        pool.register_device("guition_s3", lambda: False)
    with pytest.raises(KeyError, match="unknown_device"):
        pool.current("missing")
