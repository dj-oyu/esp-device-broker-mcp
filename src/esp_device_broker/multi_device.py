"""Multi-device broker router: per-device isolated Brokers sharing one lease pool."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .backend import Backend
from .broker import Broker, BrokerError, device_lock_path
from .config import DeviceRegistration, Settings
from .device_ledger import GatewayLedgerClient, sync_and_adopt_settings
from .lease_manager import MultiDeviceLeaseManager
from .ports import PortInfo, enumerate_ports, resolve_port


class MultiDeviceRouter:
    """Coordinates multiple per-device `Broker` instances under one unified lease pool.

    Each registered device (`[devices.<id>]`) gets its own isolated lockfile, serial
    backend, and job queue so independent devices (e.g. Guition P4 + CH340 downloader)
    can operate concurrently while sharing a single `MultiDeviceLeaseManager`.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        serial_enabled: bool = False,
        clock: Callable[[], float] = time.monotonic,
        principal_valid: Callable[[str, str, frozenset[str]], bool] | None = None,
        ports_provider: Callable[[], list[PortInfo]] = enumerate_ports,
        backend_factory: Callable[[str, DeviceRegistration], Backend] | None = None,
        lock_root: Path | None = None,
        device_sources: dict[str, str] | None = None,
        last_seen_hosts: dict[str, str] | None = None,
        ledger_client: GatewayLedgerClient | None = None,
        sync_interval_seconds: float = 10.0,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self._ports_provider = ports_provider
        self._serial_enabled = serial_enabled
        self._principal_valid = principal_valid
        self._principal_lineage: Callable[[str, str], bool] | None = None
        self._backend_factory = backend_factory
        self._lock_root = lock_root
        self._device_sources = dict(device_sources) if device_sources is not None else None
        self._last_seen_hosts = dict(last_seen_hosts) if last_seen_hosts is not None else None
        self._ledger_client = ledger_client
        self._sync_interval = sync_interval_seconds
        self._last_ledger_sync_at: float | None = None
        self._last_attached_hw: frozenset[tuple[int, int, str]] | None = None
        self._sync_lock = asyncio.Lock()
        self._started = False
        self.lease_pool = MultiDeviceLeaseManager()
        self.registrations: dict[str, DeviceRegistration] = settings.effective_devices()
        self.brokers: dict[str, Broker] = {}

        if not self.registrations:
            if settings.backend == "serial":
                return
            # Mock single-device mode
            broker = Broker(
                settings,
                clock=clock,
                lock_path=(lock_root / "default.lockfile") if lock_root else None,
                serial_enabled=serial_enabled,
                principal_valid=principal_valid,
                device_id="default",
            )
            self._attach_broker("default", broker)
            return

        multi = len(self.registrations) > 1
        for index, (device_id, reg) in enumerate(self.registrations.items()):
            # The first registered device keeps the root state directory, so the device a
            # single-device broker served before keeps its jobs, LKG and backups visible.
            # Every other device gets its own subdirectory; nothing is moved or migrated.
            dev_state_dir = (
                settings.state_dir / "devices" / device_id
                if multi and index > 0
                else settings.state_dir
            )
            # A device's broker only sees the flash registration that names this same
            # device and selector, so a flash plan can never open another device's port.
            dev_flash = {
                key: value
                for key, value in settings.flash_devices.items()
                if not multi or (key == device_id and value.selector == reg.selector)
            }
            dev_settings = settings.model_copy(
                update={
                    "serial": reg.to_serial_settings() if settings.backend == "serial" else None,
                    "devices": {},
                    "state_dir": dev_state_dir,
                    "flash_devices": dev_flash,
                }
            )
            dev_lock = (
                lock_root / f"{device_id}.lockfile"
                if lock_root is not None
                else device_lock_path(settings.backend, device_key=device_id if multi else None)
            )
            custom_backend = backend_factory(device_id, reg) if backend_factory else None
            broker = Broker(
                dev_settings,
                backend=custom_backend,
                clock=clock,
                lock_path=dev_lock,
                serial_enabled=serial_enabled,
                principal_valid=principal_valid,
                device_id=device_id,
            )
            self._attach_broker(device_id, broker)

    def _attach_broker(self, device_id: str, broker: Broker) -> None:
        # Bind this broker's LeaseManager into the shared MultiDeviceLeaseManager
        shared_mgr = self.lease_pool.register_device(device_id, broker._physical_busy)
        broker.lease_pool = self.lease_pool
        broker.leases = shared_mgr
        self.brokers[device_id] = broker

    @property
    def device_ids(self) -> tuple[str, ...]:
        return tuple(self.brokers)

    @property
    def default_broker(self) -> Broker:
        """The first registered device's broker (operator API / Web Console view)."""
        return next(iter(self.brokers.values()))

    def resolve_device(self, device_id: str | None = None) -> tuple[str, Broker]:
        if device_id is None:
            if len(self.brokers) == 1:
                only = next(iter(self.brokers))
                return only, self.brokers[only]
            raise BrokerError("device_id_required")
        broker = self.brokers.get(device_id)
        if broker is None:
            raise BrokerError("unknown_device")
        return device_id, broker

    async def start(self) -> None:
        started: list[Broker] = []
        try:
            for broker in self.brokers.values():
                await broker.start()
                started.append(broker)
            self._started = True
        except Exception:
            for broker in reversed(started):
                await broker.close()
            raise

    async def close(self) -> None:
        self._started = False
        for broker in reversed(list(self.brokers.values())):
            await broker.close()

    def _build_device_broker(
        self, device_id: str, reg: DeviceRegistration, *, multi: bool
    ) -> Broker:
        dev_state_dir = (
            self.settings.state_dir / "devices" / device_id
            if multi and self.brokers
            else self.settings.state_dir
        )
        dev_flash = {
            key: value
            for key, value in self.settings.flash_devices.items()
            if not multi or (key == device_id and value.selector == reg.selector)
        }
        dev_settings = self.settings.model_copy(
            update={
                "serial": reg.to_serial_settings() if self.settings.backend == "serial" else None,
                "devices": {},
                "state_dir": dev_state_dir,
                "flash_devices": dev_flash,
            }
        )
        dev_lock = (
            self._lock_root / f"{device_id}.lockfile"
            if self._lock_root is not None
            else device_lock_path(self.settings.backend, device_key=device_id if multi else None)
        )
        custom_backend = self._backend_factory(device_id, reg) if self._backend_factory else None
        broker = Broker(
            dev_settings,
            backend=custom_backend,
            clock=self.clock,
            lock_path=dev_lock,
            serial_enabled=self._serial_enabled,
            principal_valid=self._principal_valid,
            device_id=device_id,
        )
        if self._principal_lineage is not None:
            broker.principal_lineage = self._principal_lineage
        return broker

    async def sync_ledger_live(self, *, force: bool = False) -> bool:
        """Sync display names, presence state, and hot-plugged ledger devices without restart."""
        cfg = self.settings.device_ledger
        if cfg is None or not cfg.sync_on_startup:
            return False

        async with self._sync_lock:
            try:
                ports = self._ports_provider()
            except Exception:
                ports = []
            attached_hw = frozenset(
                (p.vid, p.pid, p.serial_number)
                for p in ports
                if p.vid is not None and p.pid is not None and p.serial_number
            )
            now = self.clock()
            if (
                not force
                and self._last_ledger_sync_at is not None
                and (now - self._last_ledger_sync_at) < self._sync_interval
                and attached_hw == self._last_attached_hw
            ):
                return False

            # Build a snapshot of current local-only registrations so ledger-adopted
            # devices can also refresh their display names/state from the gateway KV.
            local_only = {
                did: reg
                for did, reg in self.registrations.items()
                if self._device_sources is None or self._device_sources.get(did, "local") == "local"
            }
            snapshot_settings = self.settings.model_copy(
                update={"serial": None, "devices": local_only}
            )
            try:
                resolution = await asyncio.to_thread(
                    sync_and_adopt_settings,
                    snapshot_settings,
                    ports_provider=lambda: ports,
                    client=self._ledger_client,
                )
            except Exception:
                self._last_ledger_sync_at = now
                self._last_attached_hw = attached_hw
                return False

            if self._device_sources is None:
                self._device_sources = {}
            if self._last_seen_hosts is None:
                self._last_seen_hosts = {}

            ledger_by_hw = {d.hardware_key(): d for d in resolution.ledger_devices}
            # 1. Refresh metadata (display name, target, last_seen_host) for existing registrations.
            for did, reg in list(self.registrations.items()):
                updated_reg = resolution.settings.devices.get(did)
                if updated_reg is not None:
                    self.registrations[did] = updated_reg
                elif reg.selector.serial_number is not None:
                    matched = ledger_by_hw.get(
                        (reg.selector.vid, reg.selector.pid, reg.selector.serial_number)
                    )
                    if matched is not None:
                        self.registrations[did] = matched.to_device_registration()
                if did in resolution.last_seen_hosts:
                    self._last_seen_hosts[did] = resolution.last_seen_hosts[did]

            # 2. Hot-attach newly adopted ledger devices (e.g. plugged in after startup).
            for did in resolution.adopted_ids:
                reg = resolution.settings.devices[did]
                self.registrations[did] = reg
                self._device_sources[did] = "ledger"
                if did in resolution.last_seen_hosts:
                    self._last_seen_hosts[did] = resolution.last_seen_hosts[did]
                if did not in self.brokers:
                    broker = self._build_device_broker(did, reg, multi=True)
                    self._attach_broker(did, broker)
                    if self._started:
                        await broker.start()

            self._last_ledger_sync_at = now
            self._last_attached_hw = attached_hw
            return True

    def devices_status(self) -> dict[str, Any]:
        """Non-invasive status across all registered devices (1 USB enumeration)."""
        try:
            ports = self._ports_provider()
        except Exception:
            ports = []

        now = self.clock()
        items: dict[str, dict[str, Any]] = {}
        for device_id, broker in self.brokers.items():
            reg = self.registrations.get(device_id)
            presence = "mock"
            com_port: str | None = None
            if reg is not None:
                try:
                    matched = resolve_port(reg.selector, ports)
                    presence = "present"
                    com_port = matched.port
                except ValueError as exc:
                    presence = "ambiguous" if "ambiguous" in str(exc) else "missing"

            lease = self.lease_pool.current(device_id)
            lease_view = (
                {
                    "lease_id": lease.id,
                    "owner": lease.owner,
                    "work_session_id": lease.work_session_id,
                    "remaining_seconds": max(0, round(lease.deadline - now, 3)),
                    "revoked": lease.revoked,
                }
                if lease is not None
                else None
            )
            rollback_view = (
                broker._store().rollback_state(device_id) if broker.store is not None else None
            )
            entry: dict[str, Any] = {
                "device_id": device_id,
                "role": reg.role if reg else "board",
                "target": reg.target if reg else "mock",
                "protocol": reg.protocol if reg else "mock",
                "description": reg.description if reg else "",
                "usb_presence": presence,
                "com_port": com_port,
                "active_job": broker.active_job,
                "lease": lease_view,
                "rollback": rollback_view,
            }
            if self._device_sources is not None:
                entry["source"] = self._device_sources.get(device_id, "local")
            if self._last_seen_hosts is not None and device_id in self._last_seen_hosts:
                entry["last_seen_host"] = self._last_seen_hosts[device_id]
            items[device_id] = entry
        return {
            "ok": True,
            "device_count": len(items),
            "devices": items,
        }


# The device broker selected for the current MCP tool call. Set by the surface once per
# call from its explicit `device_id`; asyncio tasks and `asyncio.to_thread` copy it.
_selected: ContextVar[Broker | None] = ContextVar("esp_broker_selected_device", default=None)


@contextmanager
def selected_device(broker: Broker) -> Iterator[Broker]:
    token = _selected.set(broker)
    try:
        yield broker
    finally:
        _selected.reset(token)


class RoutedBroker:
    """The surface's `resident` when several devices are registered.

    Reads and calls go to the broker selected for this tool call; there is no implicit
    default, so an unselected access fails with `device_id_required`. Attributes the
    server installs (principal checks) are set on every device broker. Lifecycle is the
    router's: every device broker starts and closes together.
    """

    def __init__(self, router: MultiDeviceRouter) -> None:
        object.__setattr__(self, "_router", router)

    @property
    def router(self) -> MultiDeviceRouter:
        return self._router  # type: ignore[no-any-return]

    def _target(self) -> Broker:
        broker = _selected.get()
        if broker is None:
            raise BrokerError("device_id_required")
        return broker

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "principal_valid":
            self.router._principal_valid = value
        elif name == "principal_lineage":
            self.router._principal_lineage = value
        for broker in self.router.brokers.values():
            setattr(broker, name, value)

    async def start(self) -> None:
        await self.router.start()

    async def close(self) -> None:
        await self.router.close()
