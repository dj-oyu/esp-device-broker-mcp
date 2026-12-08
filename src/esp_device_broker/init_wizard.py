"""Interactive CLI wizard (`esp-broker init`) for generating a valid broker TOML profile.

Automatically discovers ESP-IDF, Python/esptool, node, git, and connected USB serial
devices from PATH, IDF_PATH, IDF_TOOLS_PATH, ESP_HOME, and pySerial metadata.
"""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .ports import PortInfo, enumerate_ports


@dataclass(frozen=True)
class DetectedEnvironment:
    default_dir: Path
    idf_path: Path | None = None
    idf_version: str = "6.0.1"
    trusted_profile: Path | None = None
    python_exe: Path | None = None
    esptool_dir: Path | None = None
    node_exe: Path | None = None
    git_exe: Path | None = None
    ports: list[PortInfo] = field(default_factory=list)


def _which_exe(names: tuple[str, ...], path_env: str | None) -> Path | None:
    for name in names:
        found = shutil.which(name, path=path_env)
        if found:
            p = Path(found).resolve()
            if p.is_file():
                return p
    return None


def _detect_idf_version(idf_path: Path | None) -> str:
    if idf_path is None:
        return "6.0.1"
    version_file = idf_path / "version.txt"
    if version_file.is_file():
        m = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?)", version_file.read_text(errors="ignore"))
        if m:
            return m.group(1)
    m = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)?)", idf_path.name)
    if m:
        return m.group(1)
    return "6.0.1"


def _find_esptool_dir(python_exe: Path | None, idf_path: Path | None) -> Path | None:
    candidates: list[Path] = []
    if python_exe is not None:
        # <venv>/Scripts/python.exe -> <venv>/Lib/site-packages
        venv_root = python_exe.parent.parent
        site_pkgs = venv_root / "Lib" / "site-packages"
        if (site_pkgs / "esptool").is_dir() or (site_pkgs / "esptool.py").is_file():
            candidates.append(site_pkgs)
        # POSIX venv fallback: <venv>/lib/python*/site-packages
        for sp in sorted((venv_root / "lib").glob("python*/site-packages"), reverse=True):
            if (sp / "esptool").is_dir() or (sp / "esptool.py").is_file():
                candidates.append(sp)
    if idf_path is not None:
        idf_esptool = idf_path / "components" / "esptool_py" / "esptool"
        if idf_esptool.is_dir():
            candidates.append(idf_esptool)
    return candidates[0].resolve() if candidates else None


def detect_environment(
    env: Mapping[str, str] | None = None,
    ports: list[PortInfo] | None = None,
) -> DetectedEnvironment:
    """Inspect environment variables (PATH, IDF_PATH, IDF_TOOLS_PATH, ESP_HOME) and USB ports."""
    environ = os.environ if env is None else env
    path_env = environ.get("PATH")

    local_app_data = environ.get("LOCALAPPDATA")
    home = Path(environ.get("USERPROFILE") or environ.get("HOME") or str(Path.home()))
    default_dir = (
        Path(local_app_data) / "DeviceBroker" if local_app_data else home / ".config" / "esp-broker"
    )

    # 1. ESP-IDF root
    idf_candidates: list[Path] = []
    for key in ("IDF_PATH", "ESP_IDF_PATH"):
        val = environ.get(key)
        if val:
            idf_candidates.append(Path(val))
    esp_home = environ.get("ESP_HOME")
    if esp_home:
        esp_home_path = Path(esp_home)
        idf_candidates.append(esp_home_path / "esp-idf")
        idf_candidates.append(esp_home_path)
        if (esp_home_path / "frameworks").is_dir():
            idf_candidates.extend(
                sorted((esp_home_path / "frameworks").glob("esp-idf*"), reverse=True)
            )
    espressif_fw = Path("C:/Espressif/frameworks")
    if espressif_fw.is_dir():
        idf_candidates.extend(sorted(espressif_fw.glob("esp-idf*"), reverse=True))
    idf_candidates.append(home / "esp" / "esp-idf")

    idf_path = next(
        (p.resolve() for p in idf_candidates if p.is_dir() and (p / "export.ps1").is_file()),
        next((p.resolve() for p in idf_candidates if p.is_dir()), None),
    )

    # 2. Trusted PowerShell profile (Initialize-Idf.ps1 or export.ps1)
    profile_candidates: list[Path] = []
    if esp_home:
        profile_candidates.append(Path(esp_home) / "Initialize-Idf.ps1")
    profile_candidates.append(Path("C:/Espressif/Initialize-Idf.ps1"))
    if idf_path is not None:
        profile_candidates.append(idf_path / "export.ps1")
    profile_candidates.append(home / "esp" / "Initialize-Idf.ps1")
    trusted_profile = next((p.resolve() for p in profile_candidates if p.is_file()), None)

    # 3. Python executable (prefer IDF Python env, fall back to PATH)
    python_candidates: list[Path] = []
    idf_py_env = environ.get("IDF_PYTHON_ENV_PATH")
    if idf_py_env:
        python_candidates.append(Path(idf_py_env) / "Scripts" / "python.exe")
    for tools_root in filter(
        None,
        [
            Path(environ["IDF_TOOLS_PATH"]) if environ.get("IDF_TOOLS_PATH") else None,
            idf_path.parent.parent if idf_path is not None else None,
            Path(esp_home) / ".espressif" if esp_home else None,
            Path(esp_home) if esp_home else None,
            Path("C:/Espressif/.espressif"),
            Path("C:/Espressif"),
        ],
    ):
        py_env_dir = tools_root / "python_env"
        if py_env_dir.is_dir():
            for env_dir in sorted(py_env_dir.glob("*"), reverse=True):
                python_candidates.append(env_dir / "Scripts" / "python.exe")
    python_exe = next((p.resolve() for p in python_candidates if p.is_file()), None)
    if python_exe is None:
        python_exe = _which_exe(("python.exe", "python"), path_env)

    # 4. esptool directory
    esptool_dir = _find_esptool_dir(python_exe, idf_path)

    # 5. node & git from PATH
    node_exe = _which_exe(("node.exe", "node"), path_env)
    git_exe = _which_exe(("git.exe", "git"), path_env)

    # 6. Connected USB serial ports (non-invasive metadata only)
    if ports is None:
        try:
            raw_ports = enumerate_ports()
        except Exception:
            raw_ports = []
    else:
        raw_ports = list(ports)
    usable_ports = [
        p
        for p in raw_ports
        if p.vid is not None and p.pid is not None and (p.serial_number or p.location)
    ]

    return DetectedEnvironment(
        default_dir=default_dir,
        idf_path=idf_path,
        idf_version=_detect_idf_version(idf_path),
        trusted_profile=trusted_profile,
        python_exe=python_exe,
        esptool_dir=esptool_dir,
        node_exe=node_exe,
        git_exe=git_exe,
        ports=usable_ports,
    )


def _toml_str(value: str) -> str:
    """Format a TOML string safely (single-quoted literal when no single quotes/newlines)."""
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_path(value: Path) -> str:
    return _toml_str(str(value))


def render_toml(config_data: dict[str, Any]) -> str:
    """Render a minimal, human-friendly broker TOML from structured wizard answers."""
    lines: list[str] = [
        "# Generated by `esp-broker init`",
        f"backend = {_toml_str(config_data['backend'])}",
        f"port = {config_data['port']}",
        f"state_dir = {_toml_path(config_data['state_dir'])}",
        "",
    ]

    devices = config_data.get("devices")
    serial = config_data.get("serial")
    if devices:
        for dev in devices:
            did = dev["id"]
            lines.append(f"[devices.{did}]")
            lines.append(f"role = {_toml_str(dev.get('role', 'board'))}")
            lines.append(f"target = {_toml_str(dev.get('target', 'auto'))}")
            lines.append(f"protocol = {_toml_str(dev.get('protocol', 'raw-serial'))}")
            if dev.get("description"):
                lines.append(f"description = {_toml_str(dev['description'])}")
            lines.append(f"[devices.{did}.selector]")
            lines.append(f"vid = 0x{dev['vid']:04x}")
            lines.append(f"pid = 0x{dev['pid']:04x}")
            if dev.get("serial_number"):
                lines.append(f"serial_number = {_toml_str(dev['serial_number'])}")
            elif dev.get("location"):
                lines.append(f"location = {_toml_str(dev['location'])}")
            lines.append("")
    elif serial:
        lines.append("[serial]")
        lines.append(f"protocol = {_toml_str(serial.get('protocol', 'pocketjs-hello-v1'))}")
        lines.append("[serial.selector]")
        lines.append(f"vid = 0x{serial['vid']:04x}")
        lines.append(f"pid = 0x{serial['pid']:04x}")
        if serial.get("serial_number"):
            lines.append(f"serial_number = {_toml_str(serial['serial_number'])}")
        elif serial.get("location"):
            lines.append(f"location = {_toml_str(serial['location'])}")
        lines.append("")

    tunnel_mode = config_data.get("tunnel_mode")
    if tunnel_mode:
        lines.append("[tunnel]")
        lines.append(f"mode = {_toml_str(tunnel_mode)}")
        lines.append("")

    webui = config_data.get("webui")
    if webui:
        lines.append("[webui]")
        lines.append(f"mode = {_toml_str(webui['mode'])}")
        lines.append(f"port = {webui['port']}")
        lines.append(f"broker_env_file = {_toml_path(webui['broker_env_file'])}")
        lines.append("")

    project = config_data.get("build_project")
    if project:
        pid = project["id"]
        lines.append(f"[build_projects.{pid}]")
        lines.append(f"project_dir = {_toml_path(project['project_dir'])}")
        lines.append(f"trusted_profile = {_toml_path(project['trusted_profile'])}")
        if project.get("build_root"):
            lines.append(f"build_root = {_toml_path(project['build_root'])}")
        lines.append(f"expected_idf = {_toml_str(project['expected_idf'])}")
        lines.append(f"target = {_toml_str(project['target'])}")
        if project.get("node_exe"):
            lines.append(f"[build_projects.{pid}.node_tool]")
            lines.append(f"executable = {_toml_path(project['node_exe'])}")
        if project.get("git_exe"):
            lines.append(f"[build_projects.{pid}.git_tool]")
            lines.append(f"executable = {_toml_path(project['git_exe'])}")
        if project.get("github_repository") and project.get("cache_root"):
            lines.append(f"[build_projects.{pid}.source_repository]")
            lines.append(f"github_repository = {_toml_str(project['github_repository'])}")
            lines.append(f"cache_root = {_toml_path(project['cache_root'])}")
        lines.append("")

    flash = config_data.get("flash_device")
    if flash:
        did = flash["id"]
        lines.append(f"[flash_devices.{did}]")
        lines.append(f"flash_bytes = {flash['flash_bytes']}")
        lines.append(f"project_id = {_toml_str(flash['project_id'])}")
        lines.append(f"esptool_directory = {_toml_path(flash['esptool_directory'])}")
        lines.append(f"backup_directory = {_toml_path(flash['backup_directory'])}")
        lines.append(f"[flash_devices.{did}.selector]")
        lines.append(f"vid = 0x{flash['vid']:04x}")
        lines.append(f"pid = 0x{flash['pid']:04x}")
        if flash.get("serial_number"):
            lines.append(f"serial_number = {_toml_str(flash['serial_number'])}")
        elif flash.get("location"):
            lines.append(f"location = {_toml_str(flash['location'])}")
        lines.append(f"[flash_devices.{did}.python_tool]")
        lines.append(f"executable = {_toml_path(flash['python_exe'])}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _ask(
    prompt: str,
    default: str = "",
    *,
    yes: bool = False,
    input_fn: Callable[[str], str] = input,
) -> str:
    if yes:
        return default
    suffix = f" [{default}]" if default else ""
    raw = input_fn(f"{prompt}{suffix}: ").strip()
    return raw if raw else default


def _ask_yes_no(
    prompt: str,
    default: bool = True,
    *,
    yes: bool = False,
    input_fn: Callable[[str], str] = input,
) -> bool:
    if yes:
        return default
    hint = "Y/n" if default else "y/N"
    raw = input_fn(f"{prompt} [{hint}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes")


def _parse_hex_or_int(raw: str) -> int:
    return int(raw.strip(), 0)


def _parse_device_selection(raw: str, count: int) -> list[int]:
    """Parse '1', '1,2,3', '1-3', or 'all' into 1-based unique sorted indices."""
    text = raw.strip().lower()
    if text == "all":
        return list(range(1, count + 1))
    picked: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, _, hi_s = part.partition("-")
            if lo_s.isdigit() and hi_s.isdigit():
                lo, hi = int(lo_s), int(hi_s)
                if 1 <= lo <= hi <= count:
                    for i in range(lo, hi + 1):
                        if i not in picked:
                            picked.append(i)
                    continue
            return []
        if part.isdigit() and 1 <= int(part) <= count:
            idx = int(part)
            if idx not in picked:
                picked.append(idx)
            continue
        return []
    return picked


def _default_device_meta(port: PortInfo, index: int) -> tuple[str, str, str]:
    """Guess sensible (device_id, role, target) from USB VID/PID."""
    if port.vid == 0x1A86:
        return (
            "ch340_downloader" if index == 1 else f"ch340_downloader_{index}",
            "downloader",
            "auto",
        )
    return (f"esp32_{index}", "board", "esp32s3")


def run_wizard(
    *,
    output_path: Path | None = None,
    yes: bool = False,
    env: Mapping[str, str] | None = None,
    ports: list[PortInfo] | None = None,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
) -> int:
    """Run the interactive setup wizard and write a validated broker TOML file."""
    detected = detect_environment(env=env, ports=ports)

    print_fn("=== esp-device-broker-mcp Setup Wizard ===")
    print_fn("Auto-detected from PATH / ESP_HOME / IDF_PATH / USB:")
    print_fn(
        f"  ESP-IDF path   : {detected.idf_path or '(not found)'} (version: {detected.idf_version})"
    )
    print_fn(f"  IDF profile    : {detected.trusted_profile or '(not found)'}")
    print_fn(f"  Python (.exe)  : {detected.python_exe or '(not found)'}")
    print_fn(f"  esptool dir    : {detected.esptool_dir or '(not found)'}")
    print_fn(f"  node (.exe)    : {detected.node_exe or '(not found)'}")
    print_fn(f"  git (.exe)     : {detected.git_exe or '(not found)'}")
    print_fn(f"  USB devices    : {len(detected.ports)} detected")
    for idx, p in enumerate(detected.ports, start=1):
        ident = f"serial={p.serial_number}" if p.serial_number else f"loc={p.location}"
        desc = p.description or "USB"
        print_fn(f"    [{idx}] {p.port}  VID=0x{p.vid:04x} PID=0x{p.pid:04x}  {ident}  ({desc})")
    print_fn("")

    default_out = output_path or (detected.default_dir / "device.local.toml")
    out_str = _ask("Config TOML output path", str(default_out), yes=yes, input_fn=input_fn)
    target_toml = Path(out_str).expanduser().resolve()
    base_dir = target_toml.parent

    default_backend = "serial" if detected.ports else "mock"
    backend = _ask("Backend mode (serial / mock)", default_backend, yes=yes, input_fn=input_fn)
    if backend not in ("serial", "mock"):
        print_fn(f"Invalid backend '{backend}'; expected 'serial' or 'mock'.")
        return 1

    port = int(_ask("Broker HTTP port", "8765", yes=yes, input_fn=input_fn))
    state_dir = Path(_ask("State directory", str(base_dir / "state"), yes=yes, input_fn=input_fn))

    serial_cfg: dict[str, Any] | None = None
    devices_cfg: list[dict[str, Any]] | None = None
    if backend == "serial":
        selected_ports: list[PortInfo] = []
        if detected.ports:
            choice = _ask(
                f"Select USB device(s) (e.g. 1, 1,2,3, 1-{len(detected.ports)}, all, or manual)",
                "1" if len(detected.ports) == 1 else "all",
                yes=yes,
                input_fn=input_fn,
            )
            if choice.strip().lower() != "manual":
                indices = _parse_device_selection(choice, len(detected.ports))
                selected_ports = [detected.ports[i - 1] for i in indices]
        if len(selected_ports) > 1:
            devices_cfg = []
            used_ids: set[str] = set()
            for idx, chosen in enumerate(selected_ports, start=1):
                def_id, def_role, def_target = _default_device_meta(chosen, idx)
                while def_id in used_ids:
                    def_id = f"{def_id}_{idx}"
                print_fn(
                    f"  Configure {chosen.port} (VID=0x{chosen.vid:04x} PID=0x{chosen.pid:04x}):"
                )
                did = _ask("    Device ID", def_id, yes=yes, input_fn=input_fn)
                used_ids.add(did)
                role = _ask("    Role (board / downloader)", def_role, yes=yes, input_fn=input_fn)
                target = _ask(
                    "    Target chip (esp32s3 / esp32p4 / esp32c6 / auto)",
                    def_target,
                    yes=yes,
                    input_fn=input_fn,
                )
                desc = _ask(
                    "    Description (optional)",
                    chosen.description or "",
                    yes=yes,
                    input_fn=input_fn,
                )
                devices_cfg.append(
                    {
                        "id": did,
                        "role": role,
                        "target": target,
                        "protocol": "raw-serial",
                        "description": desc,
                        "vid": chosen.vid,
                        "pid": chosen.pid,
                        "serial_number": chosen.serial_number,
                        "location": chosen.location,
                    }
                )
        elif len(selected_ports) == 1:
            chosen = selected_ports[0]
            serial_cfg = {
                "vid": chosen.vid,
                "pid": chosen.pid,
                "serial_number": chosen.serial_number,
                "location": chosen.location,
            }
        else:
            vid = _parse_hex_or_int(
                _ask("USB VID (e.g. 0x303a)", "0x303a", yes=yes, input_fn=input_fn)
            )
            pid = _parse_hex_or_int(
                _ask("USB PID (e.g. 0x1001)", "0x1001", yes=yes, input_fn=input_fn)
            )
            sn = _ask("USB serial number", "", yes=yes, input_fn=input_fn)
            loc = "" if sn else _ask("USB location (if no serial)", "", yes=yes, input_fn=input_fn)
            serial_cfg = {
                "vid": vid,
                "pid": pid,
                "serial_number": sn or None,
                "location": loc or None,
            }

    enable_ingress = _ask_yes_no(
        "Enable /tunnel/mcp ingress for mcp-node-agent -> mcp-gateway?",
        default=True,
        yes=yes,
        input_fn=input_fn,
    )
    tunnel_mode = "ingress" if enable_ingress else "off"

    enable_webui = _ask_yes_no(
        "Enable loopback read-only Web Console (for mcp-gateway /ui/proxy)?",
        default=True,
        yes=yes,
        input_fn=input_fn,
    )
    webui_cfg: dict[str, Any] | None = None
    if enable_webui:
        webui_port = int(_ask("WebUI loopback port", "8771", yes=yes, input_fn=input_fn))
        webui_env = Path(
            _ask(
                "WebUI read-only broker env file (must be outside any Git repo)",
                str(base_dir / "webui.env"),
                yes=yes,
                input_fn=input_fn,
            )
        )
        webui_cfg = {"mode": "local", "port": webui_port, "broker_env_file": webui_env}

    # Optional build project
    build_cfg: dict[str, Any] | None = None
    want_build = _ask_yes_no(
        "Configure an ESP-IDF build project?",
        default=bool(detected.trusted_profile) and not yes,
        yes=yes,
        input_fn=input_fn,
    )
    if want_build:
        project_id = _ask("Build project ID", "esp32", yes=yes, input_fn=input_fn)
        project_dir = Path(
            _ask("Project directory (absolute path)", str(Path.cwd()), yes=yes, input_fn=input_fn)
        )
        profile_path = Path(
            _ask(
                "Trusted ESP-IDF profile (.ps1)",
                str(detected.trusted_profile or ""),
                yes=yes,
                input_fn=input_fn,
            )
        )
        build_root_str = _ask(
            "Build output directory (optional)",
            str(base_dir / "builds"),
            yes=yes,
            input_fn=input_fn,
        )
        expected_idf = _ask(
            "ESP-IDF version label", detected.idf_version, yes=yes, input_fn=input_fn
        )
        target_chip = _ask("Target chip", "esp32s3", yes=yes, input_fn=input_fn)
        node_str = _ask(
            "node.exe path (optional)", str(detected.node_exe or ""), yes=yes, input_fn=input_fn
        )
        git_str = _ask(
            "git.exe path (optional)", str(detected.git_exe or ""), yes=yes, input_fn=input_fn
        )
        gh_repo = _ask("GitHub source repo owner/name (optional)", "", yes=yes, input_fn=input_fn)
        cache_root = (
            Path(
                _ask(
                    "Source cache directory",
                    str(base_dir / "source-cache"),
                    yes=yes,
                    input_fn=input_fn,
                )
            )
            if gh_repo
            else None
        )
        build_cfg = {
            "id": project_id,
            "project_dir": project_dir,
            "trusted_profile": profile_path,
            "build_root": Path(build_root_str) if build_root_str else None,
            "expected_idf": expected_idf,
            "target": target_chip,
            "node_exe": Path(node_str) if node_str else None,
            "git_exe": Path(git_str) if git_str else None,
            "github_repository": gh_repo or None,
            "cache_root": cache_root,
        }

    # Optional flash device
    flash_cfg: dict[str, Any] | None = None
    if serial_cfg is not None and build_cfg is not None:
        want_flash = _ask_yes_no(
            "Configure flash/backup/restore for this USB device?",
            default=bool(detected.python_exe and detected.esptool_dir) and not yes,
            yes=yes,
            input_fn=input_fn,
        )
        if want_flash:
            device_id = _ask("Flash device ID", "esp32", yes=yes, input_fn=input_fn)
            flash_bytes = int(
                _ask(
                    "Flash size in bytes (2097152 / 4194304 / 8388608 / 16777216)",
                    "8388608",
                    yes=yes,
                    input_fn=input_fn,
                )
            )
            py_exe = Path(
                _ask(
                    "Python executable (python.exe)",
                    str(detected.python_exe or ""),
                    yes=yes,
                    input_fn=input_fn,
                )
            )
            esp_dir = Path(
                _ask(
                    "esptool directory", str(detected.esptool_dir or ""), yes=yes, input_fn=input_fn
                )
            )
            backup_dir = Path(
                _ask("Backup directory", str(base_dir / "backups"), yes=yes, input_fn=input_fn)
            )
            flash_cfg = {
                "id": device_id,
                "flash_bytes": flash_bytes,
                "project_id": build_cfg["id"],
                "vid": serial_cfg["vid"],
                "pid": serial_cfg["pid"],
                "serial_number": serial_cfg.get("serial_number"),
                "location": serial_cfg.get("location"),
                "python_exe": py_exe,
                "esptool_directory": esp_dir,
                "backup_directory": backup_dir,
            }

    config_data = {
        "backend": backend,
        "port": port,
        "state_dir": state_dir,
        "serial": serial_cfg,
        "devices": devices_cfg,
        "tunnel_mode": tunnel_mode,
        "webui": webui_cfg,
        "build_project": build_cfg,
        "flash_device": flash_cfg,
    }
    toml_text = render_toml(config_data)

    # Validate against Pydantic Settings before writing to disk
    try:
        Settings.model_validate(tomllib.loads(toml_text))
    except Exception as exc:
        print_fn(f"Generated configuration failed validation: {exc}")
        return 1

    target_toml.parent.mkdir(parents=True, exist_ok=True)
    target_toml.write_text(toml_text, encoding="utf-8")

    print_fn("")
    print_fn(f"Wrote validated config: {target_toml}")
    print_fn("")
    print_fn("Next steps:")
    if webui_cfg:
        env_path = webui_cfg["broker_env_file"]
        print_fn(
            "  1. Issue read-only WebUI key:\n"
            f"     esp-broker keys issue --label webui --origin local_cli --write-env {env_path}"
        )
    if enable_ingress:
        mcp_env = base_dir / "gateway-broker.env"
        print_fn(
            "  2. Issue remote MCP key for mcp-node-agent:\n"
            "     esp-broker keys issue --label gateway --origin remote_mcp "
            f"--control --write-env {mcp_env}"
        )
        ui_flag = f" -UIURL http://127.0.0.1:{webui_cfg['port']}" if webui_cfg else ""
        print_fn(
            f"  3. Register in mcp-node-agent:\n"
            f"     .\\deploy\\windows\\mcp-node.ps1 add-http -Name <host>-broker "
            f"-TargetURL http://127.0.0.1:{port}/tunnel/mcp{ui_flag} -EnvFile {mcp_env}"
        )
    return 0
