"""Multi-device wiring: one resident server, one broker per [devices.<id>], explicit device_id.

Synthetic tokens and a mock backend named "serial"; never opens a serial port.
"""

import asyncio
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from pydantic import ValidationError
from server_ready import LOG_LEVEL, wait_until_started
from surface_harness import REMOTE, raw

from esp_device_broker.auth import AuthState
from esp_device_broker.backend import MockBackend
from esp_device_broker.client import call, connect
from esp_device_broker.config import DeviceRegistration, Settings
from esp_device_broker.models import Origin
from esp_device_broker.multi_device import MultiDeviceRouter, RoutedBroker
from esp_device_broker.ports import PortInfo
from esp_device_broker.server import create_app, resident_broker

LOCAL = "a" * 64

STACKCHAN = {"vid": 0x303A, "pid": 0x1001, "serial_number": "AA:AA:AA:AA:AA:01"}
CARDPUTER = {"vid": 0x303A, "pid": 0x1001, "serial_number": "AA:AA:AA:AA:AA:02"}
PORTS = [
    PortInfo(port="COM3", vid=0x303A, pid=0x1001, serial_number="AA:AA:AA:AA:AA:01"),
    PortInfo(port="COM9", vid=0x303A, pid=0x1001, serial_number="AA:AA:AA:AA:AA:02"),
]


class SerialNamedMock(MockBackend):
    """The mock stages under the serial backend name, so a serial Settings accepts it."""

    name = "serial"
    device = "configured-cardputer"


@pytest.fixture(scope="module")
def event_loop_policy():
    if os.name == "nt":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


def _settings(tmp_path: Path, port: int = 8765, **extra) -> Settings:
    return Settings(
        backend="serial",
        state_dir=tmp_path / "state",
        port=port,
        mock_stage_seconds=0.001,
        devices={
            "stackchan": DeviceRegistration(selector=STACKCHAN, target="esp32s3"),
            "cardputer": DeviceRegistration(selector=CARDPUTER, target="esp32s3"),
        },
        **extra,
    )


def _router(settings: Settings, tmp_path: Path) -> MultiDeviceRouter:
    return MultiDeviceRouter(
        settings,
        serial_enabled=True,
        ports_provider=lambda: list(PORTS),
        backend_factory=lambda _id, _reg: SerialNamedMock(settings.mock_stage_seconds),
        lock_root=tmp_path / "locks",
    )


@asynccontextmanager
async def serve(tmp_path: Path) -> AsyncIterator[tuple[str, RoutedBroker]]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    settings = _settings(tmp_path, port)
    resident = RoutedBroker(_router(settings, tmp_path))
    auth = AuthState({Origin.LOCAL: LOCAL, Origin.REMOTE: REMOTE})
    app = create_app(settings, resident, serial_enabled=True, auth=auth)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level=LOG_LEVEL,
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=2,
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        await wait_until_started(server, task, "multi-device server")
        yield f"http://127.0.0.1:{port}/mcp", resident
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)


def test_several_devices_build_a_router_and_one_device_keeps_the_single_broker(tmp_path: Path):
    routed = resident_broker(_settings(tmp_path), None, serial_enabled=True)
    assert isinstance(routed, RoutedBroker)
    assert routed.router.device_ids == ("stackchan", "cardputer")
    single = resident_broker(
        Settings(
            backend="serial",
            state_dir=tmp_path / "single",
            devices={"stackchan": DeviceRegistration(selector=STACKCHAN)},
        ),
        None,
        serial_enabled=True,
    )
    assert not isinstance(single, RoutedBroker)
    assert single.device_id == "stackchan"


def test_first_device_keeps_the_root_state_and_others_get_their_own(tmp_path: Path):
    router = _router(_settings(tmp_path), tmp_path)
    root = tmp_path / "state"
    assert router.brokers["stackchan"].settings.state_dir == root
    assert router.brokers["cardputer"].settings.state_dir == root / "devices" / "cardputer"
    assert router.default_broker is router.brokers["stackchan"]


def test_unselected_routed_broker_refuses_instead_of_guessing(tmp_path: Path):
    resident = RoutedBroker(_router(_settings(tmp_path), tmp_path))
    with pytest.raises(ValueError, match="device_id_required"):
        resident.status()


def test_flash_registration_must_name_a_registered_device_with_its_selector(tmp_path: Path):
    flash = {
        "flash_bytes": 8388608,
        "project_id": "app",
        "python_tool": {"executable": str(tmp_path / "python.exe")},
        "esptool_directory": str(tmp_path / "esptool"),
        "backup_directory": str(tmp_path / "backups"),
    }
    for flash_id, selector in (("other", CARDPUTER), ("cardputer", STACKCHAN)):
        with pytest.raises(ValidationError, match="flash_device_must_match_registered_device"):
            _settings(tmp_path, flash_devices={flash_id: {**flash, "selector": selector}})


async def test_devices_view_lists_every_device_without_a_device_id(tmp_path: Path):
    async with serve(tmp_path) as (url, _):
        async with connect(url, REMOTE) as client:
            listed = await call(client, "status", {"view": "devices"})
            refused = await call(client, "status", {"view": "devices", "device_id": "stackchan"})
    assert listed["ok"] and listed["device_count"] == 2
    assert listed["devices"]["stackchan"]["com_port"] == "COM3"
    assert listed["devices"]["cardputer"]["usb_presence"] == "present"
    assert refused == {"ok": False, "error": "argument_not_allowed", "field": "device_id"}


async def test_device_tools_need_an_explicit_known_device(tmp_path: Path):
    async with serve(tmp_path) as (url, _):
        async with connect(url, REMOTE) as client:
            missing = await call(client, "status", {"view": "device"})
            unknown = await call(client, "status", {"view": "device", "device_id": "nope"})
            session = await call(client, "session", {"action": "open", "owner": "remote_mcp"})
            chosen = await call(client, "status", {"view": "device", "device_id": "cardputer"})
            identity = await call(client, "status", {"view": "identity"})
    assert missing == {
        "ok": False,
        "error": "device_id_required",
        "field": "device_id",
        "devices": "stackchan,cardputer",
    }
    assert unknown == {"ok": False, "error": "unknown_device", "field": "device_id"}
    assert session["error"] == "device_id_required"
    assert chosen["ok"] and chosen["backend"] == "serial"
    assert identity["ok"] and identity["tool_set_version"] == 5


async def test_each_device_has_its_own_lease(tmp_path: Path):
    async with serve(tmp_path) as (url, resident):
        async with connect(url, REMOTE) as client:
            leases = {}
            for device_id in ("stackchan", "cardputer"):
                granted = await call(
                    client,
                    "session",
                    {
                        "action": "open",
                        "owner": "remote_mcp",
                        "lease_seconds": 60,
                        "device_id": device_id,
                    },
                )
                assert granted["ok"], granted
                leases[device_id] = granted["session"]
            # A lease of one device is not a lease of the other.
            crossed = await call(
                client,
                "session",
                {"action": "release", "session": leases["stackchan"], "device_id": "cardputer"},
            )
            released = await call(
                client,
                "session",
                {"action": "release", "session": leases["stackchan"], "device_id": "stackchan"},
            )
        brokers = resident.router.brokers
        assert brokers["stackchan"].session is None
        assert brokers["cardputer"].session is not None
    assert not crossed["ok"]
    assert released["ok"], released


async def test_submit_routes_device_kinds_and_drops_the_routing_field(tmp_path: Path):
    async with serve(tmp_path) as (url, resident):
        async with connect(url, REMOTE) as client:
            granted = await call(
                client,
                "session",
                {
                    "action": "open",
                    "owner": "remote_mcp",
                    "lease_seconds": 60,
                    "device_id": "cardputer",
                },
            )
            request = {"kind": "diagnostics", "session": granted["session"], "job_id": "d1"}
            unrouted = await call(client, "submit", request)
            # The cardputer lease is not a lease of the stackchan broker.
            wrong = await call(client, "submit", {**request, "device_id": "stackchan"})
            plan = await call(client, "submit", {**request, "device_id": "cardputer"})
        brokers = resident.router.brokers
        # The plan exists only in the store of the device it was prepared for.
        assert brokers["cardputer"]._store().plan(plan["plan_hash"]) is not None
        assert brokers["stackchan"]._store().plan(plan["plan_hash"]) is None
    assert unrouted["error"] == "device_id_required"
    assert not wrong["ok"]
    assert plan["ok"], plan


async def test_single_device_accepts_its_own_id_only(tmp_path: Path):
    from surface_harness import serve as serve_single

    async with serve_single(tmp_path, require_auth=True) as surface:
        async with connect(surface.url, REMOTE) as client:
            own = await call(client, "status", {"view": "device", "device_id": "default"})
            other = await call(client, "status", {"view": "device", "device_id": "cardputer"})
            listed = await call(client, "status", {"view": "devices"})
            _, plain, _ = await raw(client, "status", {"view": "device"})
    assert own["ok"]
    assert other == {"ok": False, "error": "unknown_device", "field": "device_id"}
    assert listed["ok"] and list(listed["devices"]) == ["default"]
    assert plain["ok"]
