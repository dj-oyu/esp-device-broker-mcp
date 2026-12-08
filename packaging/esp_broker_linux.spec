"""Linux x64 onefile build; no GUI, user config, ESP-IDF or native Tunnel client."""

from pathlib import Path
import runpy
import sys

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

root = Path(SPECPATH).parent
datas = copy_metadata("esp-device-broker-mcp", recursive=True)
datas.append((str(root / "src" / "esp_device_broker" / "flash_worker.py"), "esp_device_broker"))
analysis = Analysis(
    [str(root / "packaging" / "windows_entry.py")],
    pathex=[str(root / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=[
        *collect_submodules("esp_device_broker"),
        # The SDK's optional standalone CLI imports typer and exits if absent.
        # Our application supplies its own CLI and never uses that extra.
        *collect_submodules("mcp", filter=lambda name: not name.startswith("mcp.cli")),
        *collect_submodules("uvicorn"),
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # The Linux build has no GUI, so Tk is neither needed nor bundled.
    excludes=["pytest", "mypy", "ruff", "tkinter"],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="esp-broker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)
sys.path.insert(0, str(root / "packaging"))
runpy.run_path(str(root / "packaging" / "release_linux.py"))["record_build_runtime"](
    Path(exe.name), root
)
