"""Strict local configuration. Real serial mode additionally requires runtime opt-in."""

import re
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import build_options
from .flash_models import FlashDevice
from .models import Digest
from .ports import DeviceSelector


class SerialSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    selector: DeviceSelector
    protocol: Literal["pocketjs-hello-v1", "raw-serial"] = "pocketjs-hello-v1"
    expected_firmware_sha256: Digest | None = None
    allow_clawputer_eval: bool = False
    observe_seconds: float = Field(default=2, ge=0.1, le=10)


class DeviceRegistration(BaseModel):
    """A registered USB serial device (board or variable-purpose downloader)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    selector: DeviceSelector
    role: Literal["board", "downloader"] = "board"
    target: str = Field(default="auto", pattern=r"^[a-z0-9_-]{2,32}$")
    protocol: Literal["raw-serial", "pocketjs-hello-v1"] = "raw-serial"
    description: str = Field(default="", max_length=200)
    expected_firmware_sha256: Digest | None = None
    allow_clawputer_eval: bool = False
    observe_seconds: float = Field(default=2, ge=0.1, le=10)

    def to_serial_settings(self) -> SerialSettings:
        return SerialSettings(
            selector=self.selector,
            protocol=self.protocol,
            expected_firmware_sha256=self.expected_firmware_sha256,
            observe_seconds=self.observe_seconds,
            allow_clawputer_eval=self.allow_clawputer_eval and self.role == "board",
        )


class TunnelMetadata(BaseModel):
    """Optional ingress toggle to enable /tunnel/mcp on the loopback broker."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    mode: Literal["off", "ingress"] = "off"

    @property
    def ingress_enabled(self) -> bool:
        return self.mode == "ingress"


class DeviceLedgerSettings(BaseModel):
    """Central device ledger backed by mcp-gateway's generic namespaced KV store."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    url: str = Field(min_length=8, max_length=512)
    namespace: str = Field(
        default="esp-device-broker.devices",
        pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$",
    )
    token_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]{0,63}$")
    token_file: Path | None = None
    host_id: str | None = Field(default=None, min_length=1, max_length=128)
    sync_on_startup: bool = True
    adopt_mode: Literal["attached", "all", "off"] = "attached"
    timeout_seconds: float = Field(default=5.0, ge=0.5, le=30.0)

    @field_validator("url")
    @classmethod
    def valid_ledger_url(cls, value: str) -> str:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("invalid_device_ledger_url")
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid_device_ledger_url")
        return value.rstrip("/")

    @field_validator("token_file")
    @classmethod
    def absolute_token_file(cls, value: Path | None) -> Path | None:
        if value is not None and (
            not value.is_absolute() or ".." in value.parts or "\x00" in str(value)
        ):
            raise ValueError("absolute_device_ledger_token_file_required")
        return value

    @field_validator("host_id")
    @classmethod
    def safe_host_id(cls, value: str | None) -> str | None:
        if value is not None and any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("invalid_device_ledger_host_id")
        return value

    @model_validator(mode="after")
    def single_token_source(self) -> "DeviceLedgerSettings":
        if self.token_env is not None and self.token_file is not None:
            raise ValueError("use either token_env or token_file, not both")
        return self


class WebUISettings(BaseModel):
    """Loopback-only read-only Web Console (proxied behind mcp-gateway Google OIDC)."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    port: int = Field(default=8771, strict=True, ge=1024, le=65535)
    broker_env_file: Path
    mode: Literal["off", "local"] = "local"

    @field_validator("broker_env_file")
    @classmethod
    def require_absolute(cls, value: Path) -> Path:
        if not value.is_absolute() or ".." in value.parts or "\x00" in str(value):
            raise ValueError("absolute_webui_path_required")
        return value


class RegisteredBuildTool(BaseModel):
    """A locally registered executable path, not a remotely selectable command."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    executable: Path

    @field_validator("executable")
    @classmethod
    def absolute_executable(cls, value: Path) -> Path:
        if not value.is_absolute() or ".." in value.parts or value.suffix.casefold() != ".exe":
            raise ValueError("absolute_registered_executable_required")
        return value


class SourceRepository(BaseModel):
    """Locally trusted public GitHub origin and private snapshot root."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    github_repository: str = Field(pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+$")
    cache_root: Path
    submodule_repositories: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("submodule_repositories")
    @classmethod
    def submodule_allowlist(cls, value: list[str]) -> list[str]:
        if len({item.casefold() for item in value}) != len(value) or any(
            re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", item) is None
            or any(part in (".", "..") for part in item.split("/"))
            for item in value
        ):
            raise ValueError("registered_submodule_repository_required")
        return value

    @field_validator("github_repository")
    @classmethod
    def repository_name(cls, value: str) -> str:
        if any(part in (".", "..") for part in value.split("/")):
            raise ValueError("registered_github_repository_required")
        return value

    @field_validator("cache_root")
    @classmethod
    def cache_path(cls, value: Path) -> Path:
        if not value.is_absolute() or ".." in value.parts:
            raise ValueError("absolute_source_cache_root_required")
        return value


class BuildPreset(BaseModel):
    """A named idf.py option list (build_options grammar); the first is the default."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    args: list[str] = Field(min_length=2, max_length=build_options.MAX_ARGS)
    description: str = Field(default="", max_length=200)

    @field_validator("args")
    @classmethod
    def option_grammar(cls, value: list[str]) -> list[str]:
        build_options.parse(value)
        return value


class BuildProject(BaseModel):
    """Trusted local registration, never supplied as an MCP pathname."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    project_dir: Path
    trusted_profile: Path
    build_root: Path | None = None
    build_min_free_bytes: int = Field(default=512 * 1024 * 1024, strict=True, ge=0, le=1 << 40)
    profile_execution_policy: Literal["inherit", "RemoteSigned"] = "inherit"
    node_tool: RegisteredBuildTool | None = None
    git_tool: RegisteredBuildTool | None = None
    source_repository: SourceRepository | None = None
    # Exact external ESP-IDF version (MAJOR.MINOR.PATCH); no automatic fallback.
    expected_idf: str = Field(default="6.0.1", pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    target: str = Field(default="esp32s3", pattern=r"^[a-z0-9_-]{2,32}$")
    builds: dict[str, BuildPreset] = Field(default_factory=dict, max_length=16)

    @field_validator("builds")
    @classmethod
    def preset_names(cls, value: dict[str, BuildPreset]) -> dict[str, BuildPreset]:
        if not all(build_options.preset_ok(name) for name in value):
            raise ValueError("build_preset_name_invalid")
        return value

    @field_validator("build_root")
    @classmethod
    def absolute_build_root(cls, value: Path | None) -> Path | None:
        if value is not None and (not value.is_absolute() or ".." in value.parts):
            raise ValueError("absolute_registered_output_root_required")
        return value

    @field_validator("project_dir", "trusted_profile")
    @classmethod
    def absolute_path(cls, value: Path) -> Path:
        if not value.is_absolute() or ".." in value.parts:
            raise ValueError("absolute_registered_path_required")
        return value


class Settings(BaseModel):
    # The root model decides whether error text echoes the input: it must not carry
    # registered private paths or serials.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    backend: Literal["mock", "serial"] = "mock"
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)
    state_dir: Path = Path(".state")
    mock_stage_seconds: float = Field(default=0.15, ge=0.001, le=10)
    max_queue: int = Field(default=32, ge=1, le=256)
    max_work_sessions: int = Field(default=128, ge=1, le=1024)
    max_waiters: int = Field(default=32, ge=1, le=256)
    log_capacity: int = Field(default=256, ge=4, le=10000)
    flash_devices: dict[str, FlashDevice] = Field(default_factory=dict, max_length=8)
    build_projects: dict[str, BuildProject] = Field(default_factory=dict, max_length=16)
    devices: dict[str, DeviceRegistration] = Field(default_factory=dict, max_length=16)
    serial: SerialSettings | None = None
    tunnel: TunnelMetadata | None = None
    webui: WebUISettings | None = None
    device_ledger: DeviceLedgerSettings | None = None

    @model_validator(mode="after")
    def guard_real_mode(self) -> "Settings":
        has_serial_cfg = self.serial is not None or bool(self.devices)
        has_ledger_adopt = self.device_ledger is not None and self.device_ledger.adopt_mode != "off"
        if self.backend == "serial" and not (has_serial_cfg or has_ledger_adopt):
            raise ValueError("serial mode needs a registered device selector")
        if self.backend == "mock" and has_serial_cfg:
            raise ValueError("serial configuration is not accepted in mock mode")
        if self.serial is not None and self.devices:
            raise ValueError("use either [serial] or [devices.*], not both")
        if self.devices:
            seen: set[tuple[int, int, str | None, str | None]] = set()
            for dev in self.devices.values():
                key = (
                    dev.selector.vid,
                    dev.selector.pid,
                    dev.selector.serial_number,
                    dev.selector.location,
                )
                if key in seen:
                    raise ValueError("duplicate_device_selector")
                seen.add(key)
        if len(self.devices) > 1:
            # With several devices each flash registration must name one of them by id and
            # carry the same selector, so it is served by that device's broker only.
            for flash_id, flash in self.flash_devices.items():
                device = self.devices.get(flash_id)
                if device is None or device.selector != flash.selector:
                    raise ValueError("flash_device_must_match_registered_device")
        return self

    def effective_devices(self) -> dict[str, DeviceRegistration]:
        if self.devices:
            return dict(self.devices)
        if self.serial is not None:
            return {
                "default": DeviceRegistration(
                    selector=self.serial.selector,
                    protocol=self.serial.protocol,
                    expected_firmware_sha256=self.serial.expected_firmware_sha256,
                    observe_seconds=self.serial.observe_seconds,
                    allow_clawputer_eval=self.serial.allow_clawputer_eval,
                )
            }
        return {}


def load_settings(path: Path | None) -> Settings:
    if path is None:
        return Settings()
    with path.open("rb") as handle:
        return Settings.model_validate(tomllib.load(handle))
