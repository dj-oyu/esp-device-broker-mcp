"""Static PowerShell contracts for Start-CardputerStack.ps1 (Broker + Web Console)."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "Start-CardputerStack.ps1"


def source():
    return SCRIPT.read_text()


def test_order_is_broker_then_webui_without_legacy_gui_or_gateway():
    text = source()
    broker = text.index("Start-Cardputer.ps1') @arguments")
    webui = text.index("webui --config")
    assert broker < webui
    assert "Start-CardputerGui.ps1" not in text
    assert "gateway --config" not in text


def test_helper_console_gets_paths_only_and_drops_secrets():
    text = source()
    command = text.split("$helperCommand =", 1)[1].split("$encoded =", 1)[0]
    assert "TOKEN" not in command and "API_KEY" not in command
    assert "Remove-Item -LiteralPath (''Env:'' + $_.Name)" in command
    assert "''CARDPUTER_*''" in command and "''OPENAI_*''" in command
    assert command.index("Remove-Item") < command.index("webui --config")
    assert "--auth-source" not in command


def test_nothing_is_stopped_and_no_persistent_environment_is_written():
    text = source()
    assert "Stop-Process" not in text and "taskkill" not in text and "setx" not in text
    assert "'User'" not in text and "'Machine'" not in text
    assert "SetEnvironmentVariable" not in text
