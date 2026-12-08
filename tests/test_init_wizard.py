"""Tests for the interactive `esp-broker init` CLI setup wizard."""

from pathlib import Path

from esp_device_broker.config import load_settings
from esp_device_broker.init_wizard import detect_environment, run_wizard
from esp_device_broker.ports import PortInfo


def _make_fake_env(tmp_path: Path) -> dict[str, str]:
    esp_home = tmp_path / "Espressif"
    idf_dir = esp_home / "frameworks" / "esp-idf-v6.0.2"
    idf_dir.mkdir(parents=True)
    (idf_dir / "export.ps1").write_text("# idf export", encoding="utf-8")
    (idf_dir / "version.txt").write_text("v6.0.2\n", encoding="utf-8")
    (esp_home / "Initialize-Idf.ps1").write_text("# init", encoding="utf-8")

    py_dir = esp_home / "python_env" / "idf6.0_py3.13_env"
    (py_dir / "Scripts").mkdir(parents=True)
    (py_dir / "Scripts" / "python.exe").write_bytes(b"py")
    (py_dir / "Lib" / "site-packages" / "esptool").mkdir(parents=True)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "node.exe").write_bytes(b"node")
    (bin_dir / "git.exe").write_bytes(b"git")
    # shutil.which needs the executable bit on POSIX.
    (bin_dir / "node.exe").chmod(0o755)
    (bin_dir / "git.exe").chmod(0o755)

    return {
        "ESP_HOME": str(esp_home),
        "IDF_TOOLS_PATH": str(esp_home),
        "PATH": str(bin_dir),
        "LOCALAPPDATA": str(tmp_path / "AppData"),
        "USERPROFILE": str(tmp_path),
    }


def test_detect_environment_reads_esp_home_idf_tools_and_path(tmp_path: Path):
    env = _make_fake_env(tmp_path)
    ports = [
        PortInfo(
            port="COM7",
            vid=0x303A,
            pid=0x1001,
            serial_number="AA:BB:CC:DD",
            description="USB JTAG/serial debug unit",
        )
    ]
    detected = detect_environment(env=env, ports=ports)
    assert detected.idf_path is not None and detected.idf_path.name == "esp-idf-v6.0.2"
    assert detected.idf_version == "6.0.2"
    assert (
        detected.trusted_profile is not None
        and detected.trusted_profile.name == "Initialize-Idf.ps1"
    )
    assert detected.python_exe is not None and detected.python_exe.name == "python.exe"
    assert detected.esptool_dir is not None and detected.esptool_dir.name == "site-packages"
    assert detected.node_exe is not None and detected.node_exe.name == "node.exe"
    assert detected.git_exe is not None and detected.git_exe.name == "git.exe"
    assert len(detected.ports) == 1 and detected.ports[0].port == "COM7"


def test_wizard_non_interactive_generates_valid_serial_toml(tmp_path: Path):
    env = _make_fake_env(tmp_path)
    ports = [
        PortInfo(
            port="COM7",
            vid=0x303A,
            pid=0x1001,
            serial_number="AA:BB:CC:DD",
            description="ESP32-S3",
        )
    ]
    out = tmp_path / "out" / "device.local.toml"
    rc = run_wizard(output_path=out, yes=True, env=env, ports=ports, print_fn=lambda _: None)
    assert rc == 0
    assert out.is_file()

    settings = load_settings(out)
    assert settings.backend == "serial"
    assert settings.serial is not None
    assert settings.serial.selector.vid == 0x303A
    assert settings.serial.selector.pid == 0x1001
    assert settings.serial.selector.serial_number == "AA:BB:CC:DD"
    assert settings.tunnel is not None and settings.tunnel.mode == "ingress"
    assert settings.webui is not None and settings.webui.mode == "local"


def test_wizard_interactive_with_build_and_flash_device(tmp_path: Path):
    env = _make_fake_env(tmp_path)
    ports = [
        PortInfo(
            port="COM9",
            vid=0x303A,
            pid=0x1001,
            serial_number="SN-12345",
            description="Cardputer",
        )
    ]
    proj_dir = tmp_path / "my-firmware"
    proj_dir.mkdir()
    out = tmp_path / "cfg" / "device.local.toml"

    answers = iter(
        [
            "",  # output path (default)
            "",  # backend (default: serial)
            "",  # port (default: 8765)
            "",  # state_dir
            "1",  # USB device #1
            "y",  # tunnel ingress
            "y",  # webui
            "",  # webui port (8771)
            "",  # webui env file
            "y",  # configure build project
            "cardputer",  # project ID
            str(proj_dir),  # project dir
            "",  # trusted_profile (auto-detected)
            "",  # build_root
            "",  # target (esp32s3)
            "",  # node_exe (auto-detected)
            "",  # git_exe (auto-detected)
            "",  # github repo (skip)
            "y",  # configure flash device
            "cardputer",  # device ID
            "",  # flash_bytes (8388608)
            "",  # python_exe (auto-detected)
            "",  # esptool_dir (auto-detected)
            "",  # backup_dir
        ]
    )
    rc = run_wizard(
        output_path=out,
        yes=False,
        env=env,
        ports=ports,
        input_fn=lambda _: next(answers),
        print_fn=lambda _: None,
    )
    assert rc == 0

    settings = load_settings(out)
    assert "cardputer" in settings.build_projects
    bp = settings.build_projects["cardputer"]
    assert bp.expected_idf == "6.0.1"
    assert bp.node_tool is not None and bp.node_tool.executable.name == "node.exe"
    assert bp.git_tool is not None and bp.git_tool.executable.name == "git.exe"

    assert "cardputer" in settings.flash_devices
    fd = settings.flash_devices["cardputer"]
    assert fd.python_tool.executable.name == "python.exe"
    assert fd.esptool_directory.name == "site-packages"
    assert fd.selector.serial_number == "SN-12345"


def test_wizard_multi_device_selection_generates_devices_table(tmp_path: Path):
    env = _make_fake_env(tmp_path)
    ports = [
        PortInfo(
            port="COM3",
            vid=0x303A,
            pid=0x1001,
            serial_number="1C:29:04:D3:0E:8A",
            description="ESP32-S3",
        ),
        PortInfo(
            port="COM4", vid=0x1A86, pid=0x7523, location="1-9:x.0", description="USB-SERIAL CH340"
        ),
        PortInfo(
            port="COM5",
            vid=0x303A,
            pid=0x1001,
            serial_number="1C:64:65:00:25:BB",
            description="ESP32-P4",
        ),
    ]
    out = tmp_path / "multi" / "devices.local.toml"
    rc = run_wizard(output_path=out, yes=True, env=env, ports=ports, print_fn=lambda _: None)
    assert rc == 0

    settings = load_settings(out)
    assert settings.backend == "serial"
    assert settings.serial is None
    assert len(settings.devices) == 3
    downloaders = [d for d in settings.devices.values() if d.role == "downloader"]
    boards = [d for d in settings.devices.values() if d.role == "board"]
    assert len(downloaders) == 1 and downloaders[0].target == "auto"
    assert len(boards) == 2
