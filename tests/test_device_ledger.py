"""Tests for cross-environment device sharing via mcp-gateway's generic KV store."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from esp_device_broker.config import (
    DeviceLedgerSettings,
    DeviceRegistration,
    Settings,
    load_settings,
)
from esp_device_broker.device_ledger import (
    GatewayLedgerClient,
    LedgerError,
    run_ledger_command,
    scan_and_register_devices,
    sync_and_adopt_settings,
)
from esp_device_broker.multi_device import MultiDeviceRouter
from esp_device_broker.ports import DeviceSelector, PortInfo


class _MockGatewayKV:
    """In-memory HTTP server implementing mcp-gateway's `/internal/kv/{namespace}` contract."""

    def __init__(self, token: str = "test-internal-token") -> None:
        self.token = token
        self.data: dict[str, dict[str, dict[str, Any]]] = {}
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _check_auth(self) -> bool:
                if parent.token and self.headers.get("Authorization") != f"Bearer {parent.token}":
                    self.send_response(401)
                    self.end_headers()
                    return False
                return True

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                parts = [unquote(p) for p in parsed.path.strip("/").split("/")]
                if len(parts) == 3 and parts[:2] == ["internal", "kv"]:
                    ns = parts[2]
                    prefix = parse_qs(parsed.query).get("prefix", [""])[0]
                    with parent._lock:
                        ns_map = parent.data.get(ns, {})
                        items = [
                            entry
                            for k, entry in sorted(ns_map.items())
                            if not prefix or k.startswith(prefix)
                        ]
                    self._send_json(200, {"ok": True, "namespace": ns, "items": items})
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                parts = [unquote(p) for p in parsed.path.strip("/").split("/")]
                if len(parts) == 4 and parts[:2] == ["internal", "kv"] and parts[3] == "batch":
                    ns = parts[2]
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    updated_by = body.get("updated_by", "")
                    updated: list[dict[str, Any]] = []
                    with parent._lock:
                        ns_map = parent.data.setdefault(ns, {})
                        for item in body.get("items", []):
                            key = item["key"]
                            entry = {
                                "namespace": ns,
                                "key": key,
                                "value": item["value"],
                                "updated_by": updated_by,
                                "updated_at": 1700000000,
                                "created_at": ns_map.get(key, {}).get("created_at", 1700000000),
                            }
                            ns_map[key] = entry
                            updated.append(entry)
                        all_items = [entry for _, entry in sorted(ns_map.items())]
                    self._send_json(
                        200,
                        {"ok": True, "namespace": ns, "updated": updated, "items": all_items},
                    )
                    return
                self.send_response(404)
                self.end_headers()

            def do_DELETE(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urlsplit(self.path)
                parts = [unquote(p) for p in parsed.path.strip("/").split("/")]
                if len(parts) == 4 and parts[:2] == ["internal", "kv"]:
                    ns, key = parts[2], parts[3]
                    with parent._lock:
                        ns_map = parent.data.get(ns, {})
                        if key not in ns_map:
                            self.send_response(404)
                            self.end_headers()
                            return
                        del ns_map[key]
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_device_ledger_settings_validation(tmp_path: Path) -> None:
    token_file = tmp_path / "gw.env"
    token_file.write_text("MCP_GATEWAY_INTERNAL_TOKEN=abc\n", encoding="utf-8")

    # Serial mode with zero local devices is allowed when device_ledger adopts devices
    settings = Settings(
        backend="serial",
        state_dir=tmp_path / "state",
        device_ledger=DeviceLedgerSettings(
            url="http://127.0.0.1:9090",
            token_file=token_file,
            adopt_mode="attached",
        ),
    )
    assert settings.device_ledger is not None
    assert settings.device_ledger.namespace == "esp-device-broker.devices"

    # Rejects embedded credentials in URL
    with pytest.raises(ValueError, match="invalid_device_ledger_url"):
        DeviceLedgerSettings(url="http://user:pass@127.0.0.1:9090")

    # Rejects both token_env and token_file
    with pytest.raises(ValueError, match="use either token_env or token_file"):
        DeviceLedgerSettings(
            url="http://127.0.0.1:9090",
            token_env="MCP_GATEWAY_INTERNAL_TOKEN",
            token_file=token_file,
        )


def test_cross_environment_device_sharing_and_offline_cache(tmp_path: Path) -> None:
    gw = _MockGatewayKV(token="secret-kv")
    try:
        token_file = tmp_path / "internal.env"
        token_file.write_text("MCP_GATEWAY_INTERNAL_TOKEN=secret-kv\n", encoding="utf-8")

        port_s3 = PortInfo(
            port="COM5",
            vid=0x303A,
            pid=0x1001,
            serial_number="1C:64:65:00:25:BB",
            description="ESP32-S3",
        )
        port_p4 = PortInfo(
            port="COM7",
            vid=0x303A,
            pid=0x0020,
            serial_number="1C:29:04:D1:1E:4C",
            description="ESP32-P4",
        )
        port_ch340 = PortInfo(
            port="COM4",
            vid=0x1A86,
            pid=0x7523,
            location="1-9:x.0",
            description="CH340",
        )

        # Environment A has 2 portable boards + 1 location-only downloader
        env_a = Settings(
            backend="serial",
            state_dir=tmp_path / "state_a",
            devices={
                "guition_s3": DeviceRegistration(
                    selector=DeviceSelector(
                        vid=0x303A, pid=0x1001, serial_number="1C:64:65:00:25:BB"
                    ),
                    role="board",
                    target="esp32s3",
                    description="Guition S3",
                ),
                "guition_p4": DeviceRegistration(
                    selector=DeviceSelector(
                        vid=0x303A, pid=0x0020, serial_number="1C:29:04:D1:1E:4C"
                    ),
                    role="board",
                    target="esp32p4",
                    description="Guition P4",
                ),
                "ch340_local": DeviceRegistration(
                    selector=DeviceSelector(vid=0x1A86, pid=0x7523, location="1-9:x.0"),
                    role="downloader",
                    target="auto",
                ),
            },
            device_ledger=DeviceLedgerSettings(
                url=gw.url,
                token_file=token_file,
                host_id="win-env-a",
                adopt_mode="attached",
            ),
        )
        res_a = sync_and_adopt_settings(
            env_a, ports_provider=lambda: [port_s3, port_p4, port_ch340]
        )
        assert sorted(res_a.pushed_ids) == ["guition_p4", "guition_s3"]
        assert len(res_a.skipped_local) == 1
        assert res_a.skipped_local[0]["reason"] == "no_portable_serial_number"

        # Now move ONLY guition_s3 to Environment B (zero local [devices.*], Linux ttyACM0)
        moved_port_s3 = PortInfo(
            port="/dev/ttyACM0",
            vid=0x303A,
            pid=0x1001,
            serial_number="1C:64:65:00:25:BB",
            description="USB JTAG/serial debug unit",
        )
        env_b = Settings(
            backend="serial",
            state_dir=tmp_path / "state_b",
            device_ledger=DeviceLedgerSettings(
                url=gw.url,
                token_file=token_file,
                host_id="linux-env-b",
                adopt_mode="attached",
            ),
        )
        res_b = sync_and_adopt_settings(env_b, ports_provider=lambda: [moved_port_s3])
        assert res_b.adopted_ids == ("guition_s3",)
        assert "guition_p4" not in res_b.settings.devices
        assert res_b.settings.devices["guition_s3"].target == "esp32s3"
        assert res_b.device_sources["guition_s3"] == "ledger"
        assert res_b.last_seen_hosts["guition_s3"] == "win-env-a"

        # MultiDeviceRouter exposes the adopted device with source=ledger and live port
        router = MultiDeviceRouter(
            res_b.settings,
            serial_enabled=True,
            ports_provider=lambda: [moved_port_s3],
            lock_root=tmp_path / "locks_b",
            device_sources=res_b.device_sources,
            last_seen_hosts=res_b.last_seen_hosts,
        )
        status = router.devices_status()
        assert status["device_count"] == 1
        assert status["devices"]["guition_s3"]["usb_presence"] == "present"
        assert status["devices"]["guition_s3"]["com_port"] == "/dev/ttyACM0"
        assert status["devices"]["guition_s3"]["source"] == "ledger"
        assert status["devices"]["guition_s3"]["last_seen_host"] == "win-env-a"

        # Simulate gateway outage: Environment B still adopts guition_s3 from local cache
        gw.close()
        res_b_offline = sync_and_adopt_settings(env_b, ports_provider=lambda: [moved_port_s3])
        assert res_b_offline.used_cache is True
        assert res_b_offline.warning is not None
        assert res_b_offline.adopted_ids == ("guition_s3",)
    finally:
        try:
            gw.close()
        except Exception:
            pass


def test_scan_register_and_ledger_cli_helpers(tmp_path: Path) -> None:
    gw = _MockGatewayKV(token="cli-tok")
    try:
        token_file = tmp_path / "gw.env"
        token_file.write_text("INTERNAL_TOKEN=cli-tok\n", encoding="utf-8")

        cfg_a = tmp_path / "env_a.toml"
        cfg_a.write_text(
            "\n".join(
                [
                    "backend = 'serial'",
                    "port = 8766",
                    f"state_dir = '{tmp_path / 'state_a'}'",
                    "",
                    "[device_ledger]",
                    f"url = '{gw.url}'",
                    f"token_file = '{token_file}'",
                    "host_id = 'host-a'",
                    "adopt_mode = 'attached'",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        usb_ports = [
            PortInfo(
                port="COM5",
                vid=0x303A,
                pid=0x1001,
                serial_number="1C:64:65:00:25:BB",
                description="ESP32-S3 (COM5)",
            ),
            PortInfo(
                port="COM9",
                vid=0x303A,
                pid=0x1001,
                serial_number="44:1B:F6:E2:93:E0",
                description="ESP32-S3 (COM9)",
            ),
        ]

        scan_res = scan_and_register_devices(
            cfg_a,
            register=True,
            push=True,
            ports_provider=lambda: usb_ports,
        )
        assert scan_res["ok"] is True
        assert len(scan_res["registered"]) == 2
        assert scan_res["pushed"]["ledger_count"] == 2

        loaded_a = load_settings(cfg_a)
        assert len(loaded_a.devices) == 2

        # Environment B syncs with --write and gets the exact same device_ids written to its TOML
        cfg_b = tmp_path / "env_b.toml"
        cfg_b.write_text(
            "\n".join(
                [
                    "backend = 'serial'",
                    "port = 8767",
                    f"state_dir = '{tmp_path / 'state_b'}'",
                    "",
                    "[device_ledger]",
                    f"url = '{gw.url}'",
                    f"token_file = '{token_file}'",
                    "host_id = 'host-b'",
                    "adopt_mode = 'attached'",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        sync_b = run_ledger_command(
            "sync",
            cfg_b,
            write=True,
            ports_provider=lambda: usb_ports,
        )
        assert sorted(sync_b["written_to_config"]) == sorted(loaded_a.devices)
        loaded_b = load_settings(cfg_b)
        assert set(loaded_b.devices) == set(loaded_a.devices)

        # Delete from ledger
        first_id = next(iter(loaded_a.devices))
        del_res = run_ledger_command("delete", cfg_a, device_id=first_id)
        assert del_res["deleted"] == first_id

        client = GatewayLedgerClient(gw.url, token="cli-tok")
        assert len(client.list_devices()) == 1
        with pytest.raises(LedgerError, match="ledger_http_404"):
            client.delete_device(first_id)
    finally:
        gw.close()


@pytest.mark.asyncio
async def test_live_display_name_sync_and_hot_plug_without_restart(tmp_path: Path) -> None:
    gw = _MockGatewayKV(token="live-tok")
    try:
        token_file = tmp_path / "gw.env"
        token_file.write_text("GW_INTERNAL_TOKEN=live-tok\n", encoding="utf-8")

        port_stackchan = PortInfo(
            port="COM9",
            vid=0x303A,
            pid=0x1001,
            serial_number="44:1B:F6:E2:93:E0",
            description="USB シリアル デバイス (COM9)",
        )
        port_cardputer = PortInfo(
            port="COM3",
            vid=0x303A,
            pid=0x1001,
            serial_number="AC:A7:04:01:2E:80",
            description="Cardputer ADV",
        )

        # Host A pushes meaningful display names
        env_a = Settings(
            backend="serial",
            state_dir=tmp_path / "state_a",
            devices={
                "stackchan": DeviceRegistration(
                    selector=DeviceSelector(
                        vid=0x303A, pid=0x1001, serial_number="44:1B:F6:E2:93:E0"
                    ),
                    role="board",
                    target="esp32s3",
                    description="StackChan (CoreS3)",
                ),
                "cardputer_adv": DeviceRegistration(
                    selector=DeviceSelector(
                        vid=0x303A, pid=0x1001, serial_number="AC:A7:04:01:2E:80"
                    ),
                    role="board",
                    target="esp32s3",
                    description="Cardputer ADV",
                ),
            },
            device_ledger=DeviceLedgerSettings(
                url=gw.url, token_file=token_file, host_id="host-a", adopt_mode="attached"
            ),
        )
        sync_and_adopt_settings(env_a, ports_provider=lambda: [port_cardputer])

        # Host B has stackchan locally with a generic OS label; cardputer is not attached yet
        attached_ports: list[PortInfo] = [port_stackchan]
        env_b = Settings(
            backend="serial",
            state_dir=tmp_path / "state_b",
            devices={
                "esp32_e293e0": DeviceRegistration(
                    selector=DeviceSelector(
                        vid=0x303A, pid=0x1001, serial_number="44:1B:F6:E2:93:E0"
                    ),
                    role="board",
                    target="esp32s3",
                    description="USB シリアル デバイス (COM9)",
                ),
            },
            device_ledger=DeviceLedgerSettings(
                url=gw.url, token_file=token_file, host_id="host-b", adopt_mode="attached"
            ),
        )
        res_b = sync_and_adopt_settings(env_b, ports_provider=lambda: list(attached_ports))
        # Display name from gateway automatically overrides the generic OS port label
        assert res_b.settings.devices["esp32_e293e0"].description == "StackChan (CoreS3)"

        clock_val = [100.0]
        router_b = MultiDeviceRouter(
            res_b.settings,
            serial_enabled=True,
            clock=lambda: clock_val[0],
            ports_provider=lambda: list(attached_ports),
            lock_root=tmp_path / "locks_b",
            device_sources=res_b.device_sources,
            last_seen_hosts=res_b.last_seen_hosts,
            sync_interval_seconds=10.0,
        )
        await router_b.start()
        try:
            # Hot-plug cardputer_adv onto Host B without restarting the router
            attached_ports.append(port_cardputer)
            synced = await router_b.sync_ledger_live()
            assert synced is True
            status = router_b.devices_status()
            assert "cardputer_adv" in status["devices"]
            assert status["devices"]["cardputer_adv"]["description"] == "Cardputer ADV"
            assert status["devices"]["cardputer_adv"]["usb_presence"] == "present"
            assert status["devices"]["cardputer_adv"]["source"] == "ledger"

            # Host A renames cardputer_adv -> Host B picks up the new display name after interval
            env_a_renamed = env_a.model_copy(
                update={
                    "devices": {
                        **env_a.devices,
                        "cardputer_adv": env_a.devices["cardputer_adv"].model_copy(
                            update={"description": "Cardputer ADV (Renamed)"}
                        ),
                    }
                }
            )
            sync_and_adopt_settings(env_a_renamed, ports_provider=lambda: [])
            clock_val[0] += 15.0
            synced2 = await router_b.sync_ledger_live()
            assert synced2 is True
            status2 = router_b.devices_status()
            assert status2["devices"]["cardputer_adv"]["description"] == "Cardputer ADV (Renamed)"
        finally:
            await router_b.close()
    finally:
        gw.close()
