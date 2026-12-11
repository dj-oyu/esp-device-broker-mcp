"""Central device ledger client, offline cache, and cross-environment adoption.

Uses mcp-gateway's server-agnostic namespaced KV store (`/internal/kv/{namespace}`)
as the backing store so mcp-gateway remains decoupled from ESP-specific device schemas.
Portable USB devices are keyed by `usb:{vid:04x}:{pid:04x}:{serial_number}` so any
broker environment automatically recognizes a moved device with its canonical
`device_id`, `role`, `target`, `protocol`, and `description`.
"""

from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import DeviceLedgerSettings, DeviceRegistration, Settings
from .models import Digest
from .ports import DeviceSelector, PortInfo, enumerate_ports, resolve_port

DEFAULT_NAMESPACE = "esp-device-broker.devices"
KEY_PREFIX = "usb:"
CACHE_FILENAME = "device_ledger_cache.json"
MAX_RESPONSE_BYTES = 512 * 1024
_ENV_TOKEN_KEYS = (
    "MCP_GATEWAY_INTERNAL_TOKEN",
    "GW_INTERNAL_TOKEN",
    "INTERNAL_TOKEN",
    "GATEWAY_INTERNAL_TOKEN",
)
_GENERIC_DESC_RE = re.compile(
    r"^(?:"
    r"usb\s*シリアル\s*デバイス\s*\(com\d+\)"
    r"|usb\s+serial\s+device\s*\(com\d+\)"
    r"|usb-serial\s+\w+\s*\(com\d+\)"
    r"|usb\s+jtag/serial\s+debug\s+unit"
    r"|通信ポート\s*\(com\d+\)"
    r")$",
    re.IGNORECASE,
)


def is_generic_description(description: str) -> bool:
    """Return True when a description is empty or an OS-generated generic port label."""
    stripped = description.strip()
    return not stripped or _GENERIC_DESC_RE.match(stripped) is not None


def choose_description(local_desc: str, remote_desc: str) -> str:
    """Prefer a human-assigned display name over an empty or OS-generic port label."""
    local_clean = local_desc.strip()
    remote_clean = remote_desc.strip()
    if is_generic_description(local_clean) and not is_generic_description(remote_clean):
        return remote_clean
    return local_clean or remote_clean


class LedgerError(RuntimeError):
    """Raised when communicating with the central KV store fails."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(req.full_url, code, "redirect_not_allowed", headers, fp)


def device_kv_key(vid: int, pid: int, serial_number: str) -> str:
    """Deterministic KV key for a portable USB device."""
    return f"{KEY_PREFIX}{vid:04x}:{pid:04x}:{serial_number}"


class LedgerDevice(BaseModel):
    """Portable device entry stored as JSON value in mcp-gateway's shared KV store."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    schema_version: int = 1
    device_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    vid: int = Field(ge=0, le=65535)
    pid: int = Field(ge=0, le=65535)
    serial_number: str = Field(min_length=1, max_length=128)
    role: Literal["board", "downloader"] = "board"
    target: str = Field(default="auto", pattern=r"^[a-z0-9_-]{2,32}$")
    protocol: Literal["raw-serial", "pocketjs-hello-v1"] = "raw-serial"
    description: str = Field(default="", max_length=200)
    expected_firmware_sha256: Digest | None = None
    observe_seconds: float = Field(default=2.0, ge=0.1, le=10.0)
    last_seen_host: str = ""
    last_seen_at: int = 0
    updated_at: int = 0
    created_at: int = 0

    def hardware_key(self) -> tuple[int, int, str]:
        return (self.vid, self.pid, self.serial_number)

    def kv_key(self) -> str:
        return device_kv_key(self.vid, self.pid, self.serial_number)

    def to_device_registration(self) -> DeviceRegistration:
        return DeviceRegistration(
            selector=DeviceSelector(
                vid=self.vid,
                pid=self.pid,
                serial_number=self.serial_number,
            ),
            role=self.role,
            target=self.target,
            protocol=self.protocol,
            description=self.description,
            expected_firmware_sha256=self.expected_firmware_sha256,
            observe_seconds=self.observe_seconds,
        )


@dataclass(frozen=True)
class LedgerSyncResult:
    synced: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    devices: list[LedgerDevice]


@dataclass(frozen=True)
class LedgerResolution:
    settings: Settings
    adopted_ids: tuple[str, ...] = ()
    pushed_ids: tuple[str, ...] = ()
    skipped_local: tuple[dict[str, Any], ...] = ()
    ledger_devices: tuple[LedgerDevice, ...] = ()
    device_sources: dict[str, str] = field(default_factory=dict)
    last_seen_hosts: dict[str, str] = field(default_factory=dict)
    used_cache: bool = False
    warning: str | None = None


def _parse_env_token_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    parsed: dict[str, str] = {}
    bare_lines: list[str] = []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" in stripped:
            key, _, val = stripped.partition("=")
            key = key.strip()
            val = val.strip().strip("'\"")
            if key and val:
                parsed[key] = val
        else:
            bare_lines.append(stripped)
    for key in _ENV_TOKEN_KEYS:
        if key in parsed:
            return parsed[key]
    if len(parsed) == 1:
        return next(iter(parsed.values()))
    if len(bare_lines) == 1:
        return bare_lines[0]
    return None


def load_ledger_token(cfg: DeviceLedgerSettings) -> str | None:
    if cfg.token_env is not None:
        val = os.environ.get(cfg.token_env, "").strip()
        return val or None
    if cfg.token_file is not None:
        return _parse_env_token_file(cfg.token_file)
    return None


def _parse_ledger_device(raw: dict[str, Any]) -> LedgerDevice | None:
    cleaned = dict(raw)
    if cleaned.get("expected_firmware_sha256") == "":
        cleaned["expected_firmware_sha256"] = None
    try:
        return LedgerDevice.model_validate(cleaned)
    except Exception:
        return None


def _parse_kv_items(raw_items: Any) -> list[LedgerDevice]:
    if not isinstance(raw_items, list):
        return []
    devices: list[LedgerDevice] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        val = entry.get("value")
        if not isinstance(val, dict):
            continue
        merged = dict(val)
        if "updated_at" not in merged and isinstance(entry.get("updated_at"), int):
            merged["updated_at"] = entry["updated_at"]
        if "created_at" not in merged and isinstance(entry.get("created_at"), int):
            merged["created_at"] = entry["created_at"]
        dev = _parse_ledger_device(merged)
        if dev is not None:
            devices.append(dev)
    devices.sort(key=lambda d: d.device_id)
    return devices


class GatewayLedgerClient:
    """Device ledger client built on top of mcp-gateway's generic `/internal/kv/{namespace}` API."""

    def __init__(
        self,
        base_url: str,
        *,
        namespace: str = DEFAULT_NAMESPACE,
        token: str | None = None,
        timeout_seconds: float = 5.0,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.namespace = namespace
        self.token = token
        self.timeout_seconds = timeout_seconds
        self._now = clock or (lambda: int(time.time()))
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _ns_path(self) -> str:
        return f"/internal/kv/{urllib.parse.quote(self.namespace, safe='')}"

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise LedgerError("ledger_response_too_large")
                if not raw:
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise LedgerError("ledger_response_invalid")
                return parsed
        except urllib.error.HTTPError as exc:
            raise LedgerError(f"ledger_http_{exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise LedgerError(f"ledger_unreachable: {exc}") from exc

    def list_devices(
        self,
        *,
        vid: int | None = None,
        pid: int | None = None,
        serial_number: str | None = None,
        device_id: str | None = None,
    ) -> list[LedgerDevice]:
        qs = f"?{urllib.parse.urlencode({'prefix': KEY_PREFIX})}"
        body = self._request_json("GET", f"{self._ns_path()}{qs}")
        devices = _parse_kv_items(body.get("items"))
        out: list[LedgerDevice] = []
        for dev in devices:
            if vid is not None and dev.vid != vid:
                continue
            if pid is not None and dev.pid != pid:
                continue
            if serial_number is not None and dev.serial_number != serial_number:
                continue
            if device_id is not None and dev.device_id != device_id:
                continue
            out.append(dev)
        return out

    def sync_devices(self, host: str, devices: list[dict[str, Any]]) -> LedgerSyncResult:
        """Merge local portable devices with the shared KV store and batch-upsert changes.

        All device-specific semantics (canonical device_id preservation by hardware key,
        device_id conflict detection, last_seen_host tracking) live here so mcp-gateway
        stays a completely generic KV store.
        """
        existing = self.list_devices()
        by_hw: dict[tuple[int, int, str], LedgerDevice] = {d.hardware_key(): d for d in existing}
        id_to_hw: dict[str, tuple[int, int, str]] = {
            d.device_id: d.hardware_key() for d in existing
        }

        ts = self._now()
        synced: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        batch_items: list[dict[str, Any]] = []

        for raw in devices:
            did = str(raw.get("device_id", ""))
            sn = str(raw.get("serial_number") or "").strip()
            if not sn:
                skipped.append({"device_id": did, "reason": "serial_number_required"})
                continue
            candidate = _parse_ledger_device(
                {
                    "device_id": did,
                    "vid": raw.get("vid"),
                    "pid": raw.get("pid"),
                    "serial_number": sn,
                    "role": raw.get("role", "board"),
                    "target": raw.get("target", "auto"),
                    "protocol": raw.get("protocol", "raw-serial"),
                    "description": raw.get("description", ""),
                    "expected_firmware_sha256": raw.get("expected_firmware_sha256") or None,
                    "observe_seconds": raw.get("observe_seconds", 2.0),
                }
            )
            if candidate is None:
                skipped.append({"device_id": did, "reason": "invalid_device_record"})
                continue

            present = bool(raw.get("present", False))
            hw = candidate.hardware_key()
            prev = by_hw.get(hw)

            if prev is not None:
                # Preserve canonical device_id for the same physical hardware.
                canonical_id = prev.device_id
                last_host = host if (present and host) else prev.last_seen_host
                last_at = ts if (present and host) else prev.last_seen_at
                desc = choose_description(candidate.description, prev.description)
                target = (
                    prev.target
                    if candidate.target == "auto" and prev.target != "auto"
                    else candidate.target
                )
                exp_sha = candidate.expected_firmware_sha256 or prev.expected_firmware_sha256
                merged = LedgerDevice(
                    device_id=canonical_id,
                    vid=candidate.vid,
                    pid=candidate.pid,
                    serial_number=candidate.serial_number,
                    role=candidate.role,
                    target=target,
                    protocol=candidate.protocol,
                    description=desc,
                    expected_firmware_sha256=exp_sha,
                    observe_seconds=candidate.observe_seconds,
                    last_seen_host=last_host,
                    last_seen_at=last_at,
                    updated_at=ts,
                    created_at=prev.created_at or ts,
                )
                action = "updated"
            else:
                owner_hw = id_to_hw.get(candidate.device_id)
                if owner_hw is not None and owner_hw != hw:
                    skipped.append(
                        {"device_id": candidate.device_id, "reason": "device_id_conflict"}
                    )
                    continue
                last_host = host if (present and host) else ""
                last_at = ts if (present and host) else 0
                merged = LedgerDevice(
                    device_id=candidate.device_id,
                    vid=candidate.vid,
                    pid=candidate.pid,
                    serial_number=candidate.serial_number,
                    role=candidate.role,
                    target=candidate.target,
                    protocol=candidate.protocol,
                    description=candidate.description,
                    expected_firmware_sha256=candidate.expected_firmware_sha256,
                    observe_seconds=candidate.observe_seconds,
                    last_seen_host=last_host,
                    last_seen_at=last_at,
                    updated_at=ts,
                    created_at=ts,
                )
                id_to_hw[merged.device_id] = hw
                by_hw[hw] = merged
                action = "created"

            batch_items.append({"key": merged.kv_key(), "value": merged.model_dump(mode="json")})
            synced.append(
                {
                    "device_id": merged.device_id,
                    "serial_number": merged.serial_number,
                    "action": action,
                }
            )

        if not batch_items:
            return LedgerSyncResult(synced=synced, skipped=skipped, devices=existing)

        body = self._request_json(
            "POST",
            f"{self._ns_path()}/batch",
            {"updated_by": host, "items": batch_items},
        )
        latest = _parse_kv_items(body.get("items"))
        return LedgerSyncResult(synced=synced, skipped=skipped, devices=latest)

    def delete_device(self, device_id: str) -> None:
        matches = self.list_devices(device_id=device_id)
        if not matches:
            raise LedgerError("ledger_http_404")
        safe_key = urllib.parse.quote(matches[0].kv_key(), safe="")
        self._request_json("DELETE", f"{self._ns_path()}/{safe_key}")


def save_ledger_cache(state_dir: Path, devices: list[LedgerDevice]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / CACHE_FILENAME
    payload = {
        "devices": [d.model_dump(mode="json") for d in devices],
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".ledger-cache-", suffix=".tmp", dir=str(state_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def load_ledger_cache(state_dir: Path) -> list[LedgerDevice]:
    target = state_dir / CACHE_FILENAME
    if not target.is_file():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("devices"), list):
        return []
    out: list[LedgerDevice] = []
    for item in raw["devices"]:
        if isinstance(item, dict):
            dev = _parse_ledger_device(item)
            if dev is not None:
                out.append(dev)
    return out


def build_sync_payload(
    registrations: dict[str, DeviceRegistration],
    ports: list[PortInfo],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split local registrations into portable sync entries and non-portable skipped entries."""
    portable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for device_id, reg in registrations.items():
        if not reg.selector.serial_number:
            skipped.append({"device_id": device_id, "reason": "no_portable_serial_number"})
            continue
        present = False
        try:
            resolve_port(reg.selector, ports)
            present = True
        except ValueError:
            present = False
        portable.append(
            {
                "device_id": device_id,
                "vid": reg.selector.vid,
                "pid": reg.selector.pid,
                "serial_number": reg.selector.serial_number,
                "role": reg.role,
                "target": reg.target,
                "protocol": reg.protocol,
                "description": reg.description,
                "expected_firmware_sha256": reg.expected_firmware_sha256 or "",
                "observe_seconds": reg.observe_seconds,
                "present": present,
            }
        )
    return portable, skipped


def _attached_hardware_keys(ports: list[PortInfo]) -> set[tuple[int, int, str]]:
    keys: set[tuple[int, int, str]] = set()
    for p in ports:
        if p.vid is not None and p.pid is not None and p.serial_number:
            keys.add((p.vid, p.pid, p.serial_number))
    return keys


def sync_and_adopt_settings(
    settings: Settings,
    *,
    ports_provider: Callable[[], list[PortInfo]] = enumerate_ports,
    client: GatewayLedgerClient | None = None,
) -> LedgerResolution:
    """Sync local portable devices with mcp-gateway KV and adopt matching ledger devices."""
    cfg = settings.device_ledger
    local_devs = settings.effective_devices()
    device_sources: dict[str, str] = {did: "local" for did in local_devs}
    if cfg is None:
        return LedgerResolution(settings=settings, device_sources=device_sources)

    try:
        ports = ports_provider()
    except Exception:
        ports = []

    host_id = cfg.host_id or socket.gethostname()
    portable_payload, skipped_local = build_sync_payload(local_devs, ports)

    ledger_client = client
    if ledger_client is None:
        ledger_client = GatewayLedgerClient(
            cfg.url,
            namespace=cfg.namespace,
            token=load_ledger_token(cfg),
            timeout_seconds=cfg.timeout_seconds,
        )

    ledger_devices: list[LedgerDevice] = []
    pushed_ids: list[str] = []
    used_cache = False
    warning: str | None = None

    if cfg.sync_on_startup:
        try:
            sync_res = ledger_client.sync_devices(host_id, portable_payload)
            ledger_devices = sync_res.devices
            pushed_ids = [str(item["device_id"]) for item in sync_res.synced if "device_id" in item]
            try:
                save_ledger_cache(settings.state_dir, ledger_devices)
            except OSError:
                pass
        except LedgerError as exc:
            warning = str(exc)
            ledger_devices = load_ledger_cache(settings.state_dir)
            used_cache = True
    else:
        ledger_devices = load_ledger_cache(settings.state_dir)
        used_cache = bool(ledger_devices)

    last_seen_hosts: dict[str, str] = {}
    ledger_by_hw = {d.hardware_key(): d for d in ledger_devices}
    synced_local_devs: dict[str, DeviceRegistration] = {}
    local_meta_updated = False
    for did, reg in local_devs.items():
        if reg.selector.serial_number:
            matched = ledger_by_hw.get(
                (reg.selector.vid, reg.selector.pid, reg.selector.serial_number)
            )
            if matched is not None:
                if matched.last_seen_host:
                    last_seen_hosts[did] = matched.last_seen_host
                new_desc = choose_description(reg.description, matched.description)
                new_target = (
                    matched.target
                    if reg.target == "auto" and matched.target != "auto"
                    else reg.target
                )
                if new_desc != reg.description or new_target != reg.target:
                    reg = reg.model_copy(update={"description": new_desc, "target": new_target})
                    local_meta_updated = True
        synced_local_devs[did] = reg

    if cfg.adopt_mode == "off" or not ledger_devices:
        updated_settings = (
            settings.model_copy(update={"serial": None, "devices": synced_local_devs})
            if local_meta_updated
            else settings
        )
        return LedgerResolution(
            settings=updated_settings,
            pushed_ids=tuple(pushed_ids),
            skipped_local=tuple(skipped_local),
            ledger_devices=tuple(ledger_devices),
            device_sources=device_sources,
            last_seen_hosts=last_seen_hosts,
            used_cache=used_cache,
            warning=warning,
        )

    attached_keys = _attached_hardware_keys(ports) if cfg.adopt_mode == "attached" else None
    merged_devices: dict[str, DeviceRegistration] = dict(synced_local_devs)
    existing_hw: set[tuple[int, int, str]] = {
        (reg.selector.vid, reg.selector.pid, reg.selector.serial_number)
        for reg in synced_local_devs.values()
        if reg.selector.serial_number is not None
    }
    adopted_ids: list[str] = []

    for dev in ledger_devices:
        hw_key = dev.hardware_key()
        if hw_key in existing_hw:
            continue
        if dev.device_id in merged_devices:
            continue
        if attached_keys is not None and hw_key not in attached_keys:
            continue
        if len(merged_devices) >= 16:
            break
        merged_devices[dev.device_id] = dev.to_device_registration()
        existing_hw.add(hw_key)
        adopted_ids.append(dev.device_id)
        device_sources[dev.device_id] = "ledger"
        if dev.last_seen_host:
            last_seen_hosts[dev.device_id] = dev.last_seen_host

    if not adopted_ids and not local_meta_updated:
        return LedgerResolution(
            settings=settings,
            pushed_ids=tuple(pushed_ids),
            skipped_local=tuple(skipped_local),
            ledger_devices=tuple(ledger_devices),
            device_sources=device_sources,
            last_seen_hosts=last_seen_hosts,
            used_cache=used_cache,
            warning=warning,
        )

    merged_settings = settings.model_copy(
        update={
            "serial": None,
            "devices": merged_devices,
        }
    )
    return LedgerResolution(
        settings=merged_settings,
        adopted_ids=tuple(adopted_ids),
        pushed_ids=tuple(pushed_ids),
        skipped_local=tuple(skipped_local),
        ledger_devices=tuple(ledger_devices),
        device_sources=device_sources,
        last_seen_hosts=last_seen_hosts,
        used_cache=used_cache,
        warning=warning,
    )


def _toml_str(value: str) -> str:
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render_device_block(device_id: str, reg: DeviceRegistration) -> str:
    lines = [
        f"[devices.{device_id}]",
        f"role = {_toml_str(reg.role)}",
        f"target = {_toml_str(reg.target)}",
        f"protocol = {_toml_str(reg.protocol)}",
    ]
    if reg.description:
        lines.append(f"description = {_toml_str(reg.description)}")
    if reg.expected_firmware_sha256:
        lines.append(f"expected_firmware_sha256 = {_toml_str(reg.expected_firmware_sha256)}")
    if reg.observe_seconds != 2:
        lines.append(f"observe_seconds = {reg.observe_seconds}")
    lines.append(f"[devices.{device_id}.selector]")
    lines.append(f"vid = 0x{reg.selector.vid:04x}")
    lines.append(f"pid = 0x{reg.selector.pid:04x}")
    if reg.selector.serial_number:
        lines.append(f"serial_number = {_toml_str(reg.selector.serial_number)}")
    if reg.selector.location:
        lines.append(f"location = {_toml_str(reg.selector.location)}")
    return "\n".join(lines) + "\n"


def suggest_device_id(port: PortInfo, used_ids: set[str]) -> str:
    """Derive a stable, readable device_id from USB metadata."""
    if port.vid == 0x1A86:
        base = "ch340_downloader"
    elif port.vid == 0x303A and port.serial_number:
        suffix = re.sub(r"[^0-9a-f]", "", port.serial_number.lower())[-6:]
        base = f"esp32_{suffix}" if suffix else "esp32"
    else:
        base = "usb_device"
    candidate = base
    n = 2
    while candidate in used_ids:
        candidate = f"{base}_{n}"
        n += 1
    return candidate


def append_devices_to_toml(
    config_path: Path,
    additions: dict[str, DeviceRegistration],
) -> list[str]:
    """Append validated `[devices.<id>]` blocks to an existing TOML config atomically.

    Preserves all existing content and validates the resulting TOML against `Settings`
    before replacing the file.
    """
    if not additions:
        return []
    original = config_path.read_text(encoding="utf-8")
    parsed_before = tomllib.loads(original)
    if "serial" in parsed_before:
        raise ValueError("cannot_append_devices_when_legacy_serial_section_present")

    blocks = [render_device_block(did, reg) for did, reg in additions.items()]
    sep = "\n" if original.endswith("\n") else "\n\n"
    updated = original + sep + "\n".join(blocks)
    Settings.model_validate(tomllib.loads(updated))

    fd, tmp_name = tempfile.mkstemp(
        prefix=".device-toml-", suffix=".tmp", dir=str(config_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(updated)
        os.replace(tmp_name, config_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return list(additions)


def _client_from_settings(settings: Settings) -> GatewayLedgerClient:
    cfg = settings.device_ledger
    if cfg is None:
        raise LedgerError("device_ledger_not_configured")
    return GatewayLedgerClient(
        cfg.url,
        namespace=cfg.namespace,
        token=load_ledger_token(cfg),
        timeout_seconds=cfg.timeout_seconds,
    )


def run_ledger_command(
    action: str,
    config_path: Path,
    *,
    write: bool = False,
    adopt_all: bool = False,
    device_id: str | None = None,
    ports_provider: Callable[[], list[PortInfo]] = enumerate_ports,
    client: GatewayLedgerClient | None = None,
) -> dict[str, Any]:
    """Execute `esp-broker ledger <list|push|sync|delete>`."""
    from .config import load_settings

    settings = load_settings(config_path)
    cfg = settings.device_ledger
    if cfg is None:
        raise LedgerError("device_ledger_not_configured")
    ledger_client = client or _client_from_settings(settings)

    if action == "list":
        devices = ledger_client.list_devices()
        return {
            "ok": True,
            "namespace": cfg.namespace,
            "count": len(devices),
            "devices": [d.model_dump(mode="json") for d in devices],
        }

    if action == "delete":
        if not device_id:
            raise LedgerError("device_id_required")
        ledger_client.delete_device(device_id)
        return {"ok": True, "deleted": device_id, "namespace": cfg.namespace}

    ports = ports_provider()
    local_devs = settings.effective_devices()
    host_id = cfg.host_id or socket.gethostname()
    portable_payload, skipped_local = build_sync_payload(local_devs, ports)

    if action == "push":
        res = ledger_client.sync_devices(host_id, portable_payload)
        try:
            save_ledger_cache(settings.state_dir, res.devices)
        except OSError:
            pass
        return {
            "ok": True,
            "namespace": cfg.namespace,
            "host": host_id,
            "synced": res.synced,
            "skipped": [*skipped_local, *res.skipped],
            "ledger_count": len(res.devices),
        }

    if action == "sync":
        effective_settings = (
            settings.model_copy(
                update={
                    "device_ledger": cfg.model_copy(
                        update={"adopt_mode": "all" if adopt_all else "attached"}
                    )
                }
            )
            if cfg.adopt_mode == "off" or adopt_all
            else settings
        )
        resolution = sync_and_adopt_settings(
            effective_settings,
            ports_provider=lambda: ports,
            client=ledger_client,
        )
        written: list[str] = []
        if write and resolution.adopted_ids:
            additions = {did: resolution.settings.devices[did] for did in resolution.adopted_ids}
            written = append_devices_to_toml(config_path, additions)
        return {
            "ok": True,
            "namespace": cfg.namespace,
            "host": host_id,
            "pushed": list(resolution.pushed_ids),
            "skipped_local": list(resolution.skipped_local),
            "adopted": list(resolution.adopted_ids),
            "written_to_config": written,
            "ledger_count": len(resolution.ledger_devices),
            "used_cache": resolution.used_cache,
            "warning": resolution.warning,
        }

    raise LedgerError(f"unknown_ledger_action:{action}")


def scan_and_register_devices(
    config_path: Path,
    *,
    register: bool = False,
    push: bool = False,
    ports_provider: Callable[[], list[PortInfo]] = enumerate_ports,
    client: GatewayLedgerClient | None = None,
) -> dict[str, Any]:
    """Scan connected USB serial ports against local config and optional gateway ledger."""
    from .config import load_settings

    settings = load_settings(config_path)
    local_devs = settings.effective_devices()
    ports = [
        p
        for p in ports_provider()
        if p.vid is not None and p.pid is not None and (p.serial_number or p.location)
    ]

    ledger_by_hw: dict[tuple[int, int, str], LedgerDevice] = {}
    ledger_warning: str | None = None
    if settings.device_ledger is not None:
        try:
            ledger_client = client or _client_from_settings(settings)
            for dev in ledger_client.list_devices():
                ledger_by_hw[dev.hardware_key()] = dev
        except LedgerError as exc:
            ledger_warning = str(exc)
            for dev in load_ledger_cache(settings.state_dir):
                ledger_by_hw[dev.hardware_key()] = dev

    used_ids = set(local_devs)
    report: list[dict[str, Any]] = []
    additions: dict[str, DeviceRegistration] = {}

    for p in ports:
        matched_local_id: str | None = None
        for did, reg in local_devs.items():
            try:
                resolved = resolve_port(reg.selector, [p])
                if resolved.port == p.port:
                    matched_local_id = did
                    break
            except ValueError:
                continue

        if matched_local_id is not None:
            report.append(
                {
                    "port": p.port,
                    "vid": f"0x{p.vid:04x}" if p.vid is not None else None,
                    "pid": f"0x{p.pid:04x}" if p.pid is not None else None,
                    "serial_number": p.serial_number,
                    "status": "registered",
                    "device_id": matched_local_id,
                }
            )
            continue

        assert p.vid is not None and p.pid is not None
        ledger_match = (
            ledger_by_hw.get((p.vid, p.pid, p.serial_number)) if p.serial_number else None
        )
        if ledger_match is not None and ledger_match.device_id not in used_ids:
            new_id = ledger_match.device_id
            new_reg = ledger_match.to_device_registration()
            status = "ledger_matched"
        else:
            new_id = suggest_device_id(p, used_ids)
            role: Literal["board", "downloader"] = "downloader" if p.vid == 0x1A86 else "board"
            target = "auto" if role == "downloader" else "esp32s3"
            new_reg = DeviceRegistration(
                selector=DeviceSelector(
                    vid=p.vid,
                    pid=p.pid,
                    serial_number=p.serial_number,
                    location=None if p.serial_number else p.location,
                ),
                role=role,
                target=target,
                protocol="raw-serial",
                description=(p.description or "")[:200],
            )
            status = "unregistered"

        used_ids.add(new_id)
        if register:
            additions[new_id] = new_reg
        report.append(
            {
                "port": p.port,
                "vid": f"0x{p.vid:04x}",
                "pid": f"0x{p.pid:04x}",
                "serial_number": p.serial_number,
                "status": status,
                "suggested_device_id": new_id,
            }
        )

    registered_ids: list[str] = []
    if register and additions:
        registered_ids = append_devices_to_toml(config_path, additions)

    push_result: dict[str, Any] | None = None
    if push and settings.device_ledger is not None:
        push_result = run_ledger_command(
            "push",
            config_path,
            ports_provider=lambda: ports,
            client=client,
        )

    return {
        "ok": True,
        "detected_count": len(ports),
        "devices": report,
        "registered": registered_ids,
        "pushed": push_result,
        "warning": ledger_warning,
    }
