"""Tests for MultiDeviceRouter, [devices.*] config validation, and concurrent device leases."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from esp_device_broker.broker import BrokerError
from esp_device_broker.config import DeviceRegistration, Settings
from esp_device_broker.lease_manager import Session
from esp_device_broker.multi_device import MultiDeviceRouter
from esp_device_broker.ports import PortInfo


def _three_device_settings(tmp_path: Path) -> Settings:
    return Settings(
        backend="serial",
        state_dir=tmp_path / "state",
        devices={
            "guition_s3": DeviceRegistration(
                selector={"vid": 0x303A, "pid": 0x1001, "serial_number": "1C:29:04:D3:0E:8A"},
                role="board",
                target="esp32s3",
                protocol="raw-serial",
                description="Guition ESP32-S3",
            ),
            "guition_p4": DeviceRegistration(
                selector={"vid": 0x303A, "pid": 0x1001, "serial_number": "1C:64:65:00:25:BB"},
                role="board",
                target="esp32p4",
                protocol="raw-serial",
                description="Guition ESP32-P4",
            ),
            "ch340_downloader": DeviceRegistration(
                selector={"vid": 0x1A86, "pid": 0x7523, "location": "1-9:x.0"},
                role="downloader",
                target="auto",
                protocol="raw-serial",
                description="CH340 wired to P4-C6 GPIO",
            ),
        },
    )


def test_duplicate_device_selector_is_rejected(tmp_path: Path):
    with pytest.raises(ValidationError, match="duplicate_device_selector"):
        Settings(
            backend="serial",
            state_dir=tmp_path / "state",
            devices={
                "a": DeviceRegistration(
                    selector={"vid": 0x303A, "pid": 0x1001, "serial_number": "SAME"}
                ),
                "b": DeviceRegistration(
                    selector={"vid": 0x303A, "pid": 0x1001, "serial_number": "SAME"}
                ),
            },
        )


@pytest.mark.asyncio
async def test_multi_device_router_discovers_all_three_and_shares_unified_lease_pool(
    tmp_path: Path,
):
    ports = [
        PortInfo(port="COM3", vid=0x303A, pid=0x1001, serial_number="1C:29:04:D3:0E:8A"),
        PortInfo(port="COM4", vid=0x1A86, pid=0x7523, location="1-9:x.0"),
        PortInfo(port="COM5", vid=0x303A, pid=0x1001, serial_number="1C:64:65:00:25:BB"),
    ]
    settings = _three_device_settings(tmp_path)
    router = MultiDeviceRouter(
        settings,
        serial_enabled=True,
        ports_provider=lambda: ports,
        lock_root=tmp_path / "locks",
    )
    await router.start()
    try:
        assert set(router.device_ids) == {"guition_s3", "guition_p4", "ch340_downloader"}

        # Omitting device_id when >1 device is registered must fail explicitly
        with pytest.raises(BrokerError, match="device_id_required"):
            router.resolve_device(None)

        # Grant concurrent leases for P4 + CH340 under ONE unified WorkSession
        router.lease_pool.grant(
            Session(
                capability="cap-p4",
                id="lease-p4",
                owner="remote_mcp",
                deadline=router.clock() + 60.0,
                work_session_id="ws-p4-c6",
                device_id="guition_p4",
            )
        )
        router.lease_pool.grant(
            Session(
                capability="cap-c6",
                id="lease-c6",
                owner="remote_mcp",
                deadline=router.clock() + 60.0,
                work_session_id="ws-p4-c6",
                device_id="ch340_downloader",
            )
        )

        # Both brokers see their own lease through the shared lease pool
        _, p4_broker = router.resolve_device("guition_p4")
        _, ch_broker = router.resolve_device("ch340_downloader")
        _, s3_broker = router.resolve_device("guition_s3")
        assert p4_broker.session is not None and p4_broker.session.id == "lease-p4"
        assert ch_broker.session is not None and ch_broker.session.id == "lease-c6"
        assert s3_broker.session is None

        # Non-invasive status reports all 3 devices with live COM ports & leases
        st = router.devices_status()
        assert st["ok"] is True and st["device_count"] == 3
        assert st["devices"]["guition_s3"]["com_port"] == "COM3"
        assert st["devices"]["guition_s3"]["usb_presence"] == "present"
        assert st["devices"]["guition_p4"]["com_port"] == "COM5"
        assert st["devices"]["guition_p4"]["lease"]["work_session_id"] == "ws-p4-c6"
        assert st["devices"]["ch340_downloader"]["role"] == "downloader"
        assert st["devices"]["ch340_downloader"]["com_port"] == "COM4"
        assert st["devices"]["ch340_downloader"]["target"] == "auto"

        # Unplugging COM4 marks only ch340_downloader missing while S3/P4 stay present
        ports.pop(1)
        st2 = router.devices_status()
        assert st2["devices"]["ch340_downloader"]["usb_presence"] == "missing"
        assert st2["devices"]["guition_s3"]["usb_presence"] == "present"
        assert st2["devices"]["guition_p4"]["usb_presence"] == "present"
    finally:
        await router.close()
