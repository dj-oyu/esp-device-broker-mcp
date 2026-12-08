"""Tests for webui_launch.prepare (local / tailnet only, no Google secret file)."""

from pathlib import Path

import pytest

from esp_device_broker import webui_launch

KEY = "cpk_" + "a" * 32 + "." + "b" * 64


def test_prepare_loads_minimal_webui_config(tmp_path: Path):
    env_file = tmp_path / "webui.env"
    env_file.write_text(f"MCP_AUTH_TOKEN={KEY}\n", encoding="utf-8")
    env_file.chmod(0o600)
    cfg_file = tmp_path / "broker.toml"
    cfg_file.write_text(
        'backend = "mock"\nport = 8765\n\n[webui]\nmode = "local"\n'
        f"port = 8771\nbroker_env_file = '{env_file}'\n",
        encoding="utf-8",
    )
    prepared = webui_launch.prepare(cfg_file)
    assert prepared.webui.mode == "local"
    assert prepared.webui.port == 8771
    assert prepared.broker.token == KEY


def test_prepare_rejects_port_conflict(tmp_path: Path):
    env_file = tmp_path / "webui.env"
    env_file.write_text(f"MCP_AUTH_TOKEN={KEY}\n", encoding="utf-8")
    env_file.chmod(0o600)
    cfg_file = tmp_path / "broker.toml"
    cfg_file.write_text(
        'backend = "mock"\nport = 8765\n\n[webui]\nmode = "local"\n'
        f"port = 8765\nbroker_env_file = '{env_file}'\n",
        encoding="utf-8",
    )
    with pytest.raises(webui_launch.LaunchError, match="webui_port_conflict"):
        webui_launch.prepare(cfg_file)
