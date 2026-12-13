"""Static PowerShell contracts for the resident broker service launcher and its task installer."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "Start-BrokerService.ps1"
INSTALLER = ROOT / "Install-BrokerServiceTask.ps1"


def service():
    return SERVICE.read_text()


def installer():
    return INSTALLER.read_text()


def test_scripts_are_ascii_for_windows_powershell_51():
    for path in (SERVICE, INSTALLER):
        path.read_bytes().decode("ascii")


def test_banner_names_the_script_and_its_version():
    text = service()
    assert "Start-BrokerService.ps1" in text.split("$ServiceName =", 1)[1].splitlines()[0]
    identity = text.split("$identity =", 1)[1].split("Write-Log", 1)[0]
    assert "script_sha256" in identity and "git=" in identity and "exe_sha256" in identity
    assert "rev-parse --short=12 HEAD" in text and "-dirty" in text
    assert text.index("$identity =") < text.index("Find-ExistingInstances\n")


def test_existing_instance_is_not_killed_without_force_or_confirmation():
    text = service()
    guard = text.split("$scan = Find-ExistingInstances", 1)[1].split("# ----", 1)[0]
    assert "if ($Force) {" in guard and "Confirm-Takeover" in guard
    assert guard.index("if (!$go) {") < guard.index("taskkill.exe")
    assert "exit 3" in guard
    # Non-interactive runs (Task Scheduler) never prompt and default to No.
    confirm = text.split("function Confirm-Takeover", 1)[1].split("\n}\n", 1)[0]
    assert "if (!(Test-ConsoleInteractive)) { return $false }" in confirm
    assert "'^-noni'" in text


def test_device_work_blocks_takeover_even_with_force():
    text = service()
    guard = text.split("$scan = Find-ExistingInstances", 1)[1].split("# ----", 1)[0]
    assert guard.index("if ($busy) {") < guard.index("if ($Force) {")
    assert "exit 5" in guard
    assert "flash" in text.split("$DeviceWorkerPattern =", 1)[1].splitlines()[0]


def test_instance_lock_is_per_profile():
    text = service()
    assert "Threading.Mutex" in text and "esp-device-broker-service-$profileKey" in text
    assert "AbandonedMutexException" in text


def test_tokens_stay_process_only_and_out_of_webui():
    text = service()
    serve = text.split("function Start-Serve", 1)[1].split("function Start-WebUI", 1)[0]
    assert (
        "'Process'" in serve
        and "'User'" not in text
        and "'Machine'" not in text
        and "setx" not in text
    )
    assert serve.index(
        "SetEnvironmentVariable('BROKER_LOCAL_TOKEN', $null, 'Process')"
    ) > serve.index("Start-Child 'serve'")
    assert "Write-Log" not in serve and "Write-Host" not in serve
    webui = text.split("function Start-WebUI", 1)[1].split("\n}\n", 1)[0]
    assert webui.index("'BROKER_*'") < webui.index("Start-Child 'webui'")
    assert "--auth-source" not in webui


def test_children_are_hidden_and_never_doubled_on_the_port():
    text = service()
    child = text.split("function Start-Child", 1)[1].split("\n}\n", 1)[0]
    assert "-NoNewWindow" in child and "RedirectStandardError" in child
    assert "wt.exe" not in text
    loop = text.split("while ($true) {", 1)[1]
    assert loop.index("if (Test-Listener $Port) {") < loop.index("$serveProc = Start-Serve")


def test_repeated_failures_back_off_for_both_children():
    text = service()
    assert "$MaxRestartDelaySeconds = 900" in text and "$StableSeconds = 300" in text
    delay = text.split("function Get-RestartDelay", 1)[1].split("\n}\n", 1)[0]
    assert "[Math]::Pow(2," in delay and "[Math]::Min($limit," in delay
    loop = text.split("while ($true) {", 1)[1]
    for child in ("serve", "webui"):
        assert f"Get-RestartDelay ${child}Failures" in loop
        assert f"${child}RetryAt = (Get-Date).AddSeconds($delay)" in loop


def test_task_is_headless_non_interactive_and_never_forces():
    text = installer()
    assert "conhost.exe" in text and "'--headless '" in text
    assert "-NonInteractive" in text
    assert "-Force -" not in text.split("$arguments =", 1)[1].split("$user =", 1)[0]
    assert "' -Force'" not in text
    assert (
        "-AtLogOn" in text
        and "-RunLevel Limited" in text
        and "-MultipleInstances IgnoreNew" in text
    )
    assert "Start-BrokerService.ps1" in text
    assert "Stop-Process" not in text and "taskkill" not in text
