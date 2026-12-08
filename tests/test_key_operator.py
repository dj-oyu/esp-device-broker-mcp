"""Local handoff tests use synthetic keys and fake terminals, never real credentials."""

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from esp_device_broker import key_operator
from esp_device_broker.key_operator import KeyOperatorError, run
from esp_device_broker.key_registry import KeyRegistry, KeyRegistryError
from esp_device_broker.models import Origin


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class Factory:
    def __init__(self) -> None:
        self.calls: list[bool] = []
        self.random_sizes: list[int] = []
        self.counter = 0

    def random(self, size: int) -> bytes:
        self.random_sizes.append(size)
        self.counter += 1
        return self.counter.to_bytes(size, "big")

    def __call__(self, path: Path, *, create: bool = True) -> KeyRegistry:
        self.calls.append(create)
        return KeyRegistry(
            path, clock=lambda: 1_700_000_000.0, random_bytes=self.random, create=create
        )


def parameters(factory: Factory, output: Terminal | None = None) -> dict[str, Any]:
    return {
        "input_stream": Terminal(),
        "output_stream": Terminal() if output is None else output,
        "registry_factory": factory,
    }


def confirmed(exact: str) -> Callable[[str], str]:
    return lambda prompt: exact


def _interrupted(prompt: str) -> str:
    raise KeyboardInterrupt


@pytest.mark.parametrize(
    "confirm",
    [confirmed("no"), confirmed("issue"), confirmed("ISSUE "), confirmed(""), _interrupted],
)
def test_issue_denial_creates_no_database_or_key(
    tmp_path: Path, confirm: Callable[[str], str]
) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    with pytest.raises(KeyOperatorError, match="^key_action_cancelled$"):
        run("issue", path, label="remote", confirm=confirm, **parameters(factory))
    assert not path.exists()
    assert factory.calls == []
    assert factory.random_sizes == []


@pytest.mark.parametrize("input_tty,output_tty", [(False, True), (True, False)])
@pytest.mark.parametrize("command", ["issue", "verify"])
def test_piped_sensitive_commands_rejected(
    tmp_path: Path, input_tty: bool, output_tty: bool, command: key_operator.KeyCommand
) -> None:
    factory = Factory()
    incoming = Terminal() if input_tty else io.StringIO()
    outgoing = Terminal() if output_tty else io.StringIO()
    with pytest.raises(KeyOperatorError, match="^key_interactive_terminal_required$"):
        run(
            command,
            tmp_path / "keys.sqlite3",
            label="remote",
            confirm=confirmed("ISSUE"),
            input_stream=incoming,
            output_stream=outgoing,
            registry_factory=factory,
        )
    assert factory.calls == []
    assert factory.random_sizes == []


def test_issue_discloses_scope_ttl_and_warning_before_generating(tmp_path: Path) -> None:
    factory = Factory()
    output = Terminal()
    path = tmp_path / "keys.sqlite3"

    def approve(prompt: str) -> str:
        assert "Type ISSUE" in prompt
        assert "Scopes: read, control" in output.getvalue()
        assert "Origin: local_cli" in output.getvalue()
        assert "Expires after: 10 seconds" in output.getvalue()
        assert "scrollback" in output.getvalue() and "recording" in output.getvalue()
        assert factory.calls == [] and factory.random_sizes == []
        assert not path.exists()
        return "ISSUE"

    result = run(
        "issue",
        path,
        label="operator",
        origin=Origin.LOCAL,
        control=True,
        ttl_seconds=10,
        confirm=approve,
        **parameters(factory, output),
    )
    assert result["token_shown"] is True
    assert result["key"]["origin"] == "local_cli"  # type: ignore[index]
    assert result["key"]["scopes"] == ["control", "read"]  # type: ignore[index]
    token = output.getvalue().split("API key (shown once): ")[1].strip()
    assert output.getvalue().count(token) == 1
    assert token not in repr(result) and token not in json.dumps(result)
    assert factory.calls == [True] and factory.random_sizes == [16, 32]
    registry = factory(path, create=False)
    assert registry.authenticate("Bearer " + token) is not None
    assert token.encode() not in path.read_bytes()


def test_default_issue_is_remote_read_one_hour(tmp_path: Path) -> None:
    factory = Factory()
    output = Terminal()
    result = run(
        "issue",
        tmp_path / "keys.sqlite3",
        label="remote",
        confirm=confirmed("ISSUE"),
        **parameters(factory, output),
    )
    metadata = result["key"]
    assert isinstance(metadata, dict)
    assert metadata["origin"] == "remote_mcp"
    assert metadata["scopes"] == ["read"]
    assert metadata["expires_at"] - metadata["issued_at"] == 3600


@pytest.mark.parametrize("command", ["list", "rotate"])
def test_missing_database_never_created(tmp_path: Path, command: key_operator.KeyCommand) -> None:
    factory = Factory()
    path = tmp_path / "absent.sqlite3"
    with pytest.raises(KeyRegistryError, match="^key_registry_unavailable$"):
        run(
            command,
            path,
            key_id="cpk_" + "a" * 32,
            confirm=confirmed("ISSUE"),
            **parameters(factory),
        )
    assert not path.exists()
    assert factory.random_sizes == []
    assert factory.calls == [False]


def test_list_and_verify_only_return_safe_metadata(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    registry = factory(path)
    key = registry.issue("remote", Origin.REMOTE)
    output = Terminal()
    listed = run(
        "list",
        path,
        input_stream=io.StringIO(),
        output_stream=io.StringIO(),
        registry_factory=factory,
    )
    result = run(
        "verify", path, secret_input=lambda prompt: key.token, **parameters(factory, output)
    )
    assert result["valid"] is True
    assert result["principal"]["key_id"] == key.metadata.key_id  # type: ignore[index]
    assert result["principal"]["origin"] == "remote_mcp"  # type: ignore[index]
    assert key.token not in json.dumps(listed) + json.dumps(result) + output.getvalue()
    assert factory.random_sizes == [16, 32]


def test_invalid_verify_does_not_echo_input(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    factory(path).close()
    output = Terminal()
    private = "synthetic-secret-invalid"
    result = run("verify", path, secret_input=lambda prompt: private, **parameters(factory, output))
    assert result == {"valid": False}
    assert private not in repr(result) + output.getvalue()


def test_getpass_echo_fallback_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import warnings

    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    factory(path).close()

    def echo_fallback(prompt: str, stream: object) -> str:
        warnings.warn("synthetic echo fallback", key_operator.getpass.GetPassWarning, stacklevel=2)
        pytest.fail("Fallback must abort before reading echoing input")

    monkeypatch.setattr(key_operator.getpass, "getpass", echo_fallback)
    with pytest.raises(KeyOperatorError, match="^key_hidden_input_unavailable$"):
        run("verify", path, **parameters(factory))


def test_rotate_discloses_inherited_scope_and_revokes_only_after_confirmation(
    tmp_path: Path,
) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    registry = factory(path)
    old = registry.issue("controller", Origin.REMOTE, scopes={"control"})
    output = Terminal()

    def approve(prompt: str) -> str:
        assert "Scopes: read, control" in output.getvalue()
        assert "Expires after: 20 seconds" in output.getvalue()
        assert "revoked immediately" in output.getvalue()
        assert registry.authenticate("Bearer " + old.token) is not None
        assert factory.random_sizes == [16, 32]
        return "ROTATE " + old.metadata.key_id

    result = run(
        "rotate",
        path,
        key_id=old.metadata.key_id,
        ttl_seconds=20,
        confirm=approve,
        **parameters(factory, output),
    )
    new_token = output.getvalue().split("API key (shown once): ")[1].strip()
    assert output.getvalue().count(new_token) == 1
    assert new_token not in repr(result)
    assert old.token not in output.getvalue()
    assert registry.authenticate("Bearer " + old.token) is None
    assert registry.authenticate("Bearer " + new_token) is not None


def test_cancelled_rotation_keeps_old_key_and_generates_nothing(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    registry = factory(path)
    old = registry.issue("remote", Origin.REMOTE)
    with pytest.raises(KeyOperatorError, match="^key_action_cancelled$"):
        run(
            "rotate",
            path,
            key_id=old.metadata.key_id,
            confirm=confirmed("no"),
            **parameters(factory),
        )
    assert registry.authenticate("Bearer " + old.token) is not None
    assert registry.list_keys() == [old.metadata]
    assert factory.random_sizes == [16, 32]


def test_revoke_requires_exact_confirmation_and_returns_no_token(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    registry = factory(path)
    key = registry.issue("remote", Origin.REMOTE)
    with pytest.raises(KeyOperatorError, match="^key_action_cancelled$"):
        run(
            "revoke",
            path,
            key_id=key.metadata.key_id,
            confirm=confirmed("REVOKE"),
            **parameters(factory),
        )
    assert registry.authenticate("Bearer " + key.token) is not None
    output = Terminal()
    result = run(
        "revoke",
        path,
        key_id=key.metadata.key_id,
        confirm=confirmed("REVOKE " + key.metadata.key_id),
        **parameters(factory, output),
    )
    assert result == {"key_id": key.metadata.key_id, "revoked": True}
    assert registry.authenticate("Bearer " + key.token) is None
    assert key.token not in repr(result) + output.getvalue()


@pytest.mark.parametrize("partial", [False, True])
def test_failed_token_display_revokes_without_redisplay(tmp_path: Path, partial: bool) -> None:
    class FailingTerminal(Terminal):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        def write(self, value: str) -> int:
            if value.startswith("API key (shown once): "):
                self.attempts += 1
                if partial:
                    return super().write(value[:10])
                raise OSError("synthetic terminal failure")
            return super().write(value)

    factory = Factory()
    output = FailingTerminal()
    path = tmp_path / "keys.sqlite3"
    with pytest.raises(KeyOperatorError, match="^key_display_failed_new_key_revoked$"):
        run(
            "issue", path, label="remote", confirm=confirmed("ISSUE"), **parameters(factory, output)
        )
    assert output.attempts == 1
    registry = factory(path, create=False)
    assert registry.list_keys()[0].revoked_at is not None
    assert "synthetic terminal failure" not in output.getvalue()


@pytest.mark.parametrize("ttl", [0])
def test_invalid_expiry_never_prompts_or_creates(tmp_path: Path, ttl: int) -> None:
    factory = Factory()
    output = Terminal()
    with pytest.raises(KeyOperatorError, match="^invalid_key_expiry$"):
        run(
            "issue",
            tmp_path / "keys.sqlite3",
            label="remote",
            ttl_seconds=ttl,
            confirm=confirmed("ISSUE"),
            **parameters(factory, output),
        )
    assert output.getvalue() == ""
    assert factory.calls == []


@pytest.mark.parametrize(
    ("command", "interrupt", "during"),
    [("issue", KeyboardInterrupt, "write"), ("rotate", SystemExit, "flush")],
)
def test_interrupted_token_display_revokes_before_propagating_without_secret(
    tmp_path: Path,
    command: key_operator.KeyCommand,
    interrupt: type[BaseException],
    during: str,
) -> None:
    class InterruptedTerminal(Terminal):
        def __init__(self) -> None:
            super().__init__()
            self.token_attempts = 0
            self.secret_line = ""

        def write(self, value: str) -> int:
            if value.startswith("API key (shown once): "):
                self.token_attempts += 1
                self.secret_line = value
                if during == "write":
                    raise interrupt(value)
            return super().write(value)

        def flush(self) -> None:
            if self.secret_line and during == "flush":
                raise interrupt(self.secret_line)
            super().flush()

    factory = Factory()
    output = InterruptedTerminal()
    path = tmp_path / "keys.sqlite3"
    identifier = None
    phrase = "ISSUE"
    if command == "rotate":
        old = factory(path).issue("remote", Origin.REMOTE)
        identifier = old.metadata.key_id
        phrase = "ROTATE " + identifier
    with pytest.raises(interrupt) as caught:
        run(
            command,
            path,
            label="remote",
            key_id=identifier,
            confirm=confirmed(phrase),
            **parameters(factory, output),
        )
    assert output.token_attempts == 1
    token = output.secret_line.removeprefix("API key (shown once): ").strip()
    assert token and token not in str(caught.value) + repr(caught.value)
    registry = factory(path, create=False)
    assert all(key.revoked_at is not None for key in registry.list_keys())
    assert registry.authenticate("Bearer " + token) is None


def _rotate_capturing_prompt(
    factory: Factory, path: Path, key_id: str, **extra: Any
) -> tuple[dict[str, object], str]:
    output = Terminal()
    seen: list[str] = []

    def approve(prompt: str) -> str:
        seen.append(output.getvalue())
        return "ROTATE " + key_id

    result = run(
        "rotate", path, key_id=key_id, confirm=approve, **extra, **parameters(factory, output)
    )
    return result, seen[0]


def _lifetime(result: dict[str, object]) -> float:
    key = result["key"]
    assert isinstance(key, dict)
    return float(key["expires_at"]) - float(key["issued_at"])


def test_rotate_without_ttl_keeps_original_lifetime_and_shows_it(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    old = factory(path).issue("remote", Origin.REMOTE, ttl_seconds=30 * 86400)
    result, prompt = _rotate_capturing_prompt(factory, path, old.metadata.key_id)
    assert _lifetime(result) == 30 * 86400
    assert "Expires after: 2592000 seconds (30d 0h) - the current key's original lifetime" in prompt


def test_rotate_of_default_key_keeps_one_hour(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    old = factory(path).issue("remote", Origin.REMOTE)
    result, prompt = _rotate_capturing_prompt(factory, path, old.metadata.key_id)
    assert _lifetime(result) == 3600
    assert "Expires after: 3600 seconds (1h 0m)" in prompt


def test_rotate_explicit_ttl_wins(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    old = factory(path).issue("remote", Origin.REMOTE, ttl_seconds=30 * 86400)
    result, prompt = _rotate_capturing_prompt(factory, path, old.metadata.key_id, ttl_seconds=7200)
    assert _lifetime(result) == 7200
    assert "Expires after: 7200 seconds (2h 0m) - as requested" in prompt


def test_rotate_explicit_ttl_above_maximum_is_rejected_before_prompt(tmp_path: Path) -> None:
    factory = Factory()
    path = tmp_path / "keys.sqlite3"
    old = factory(path).issue("remote", Origin.REMOTE)
    with pytest.raises(KeyOperatorError, match="^invalid_key_expiry$"):
        run(
            "rotate",
            path,
            key_id=old.metadata.key_id,
            ttl_seconds=30 * 86400 + 1,
            confirm=lambda prompt: pytest.fail("must not prompt"),
            **parameters(factory),
        )


@pytest.mark.parametrize(
    "span,expected", [(30 * 86400 + 500, 30 * 86400), (0.4, 1), (86399.6, 86400)]
)
def test_inherited_lifetime_is_rounded_and_capped(span: float, expected: int) -> None:
    from esp_device_broker.key_registry import KeyMetadata

    key = KeyMetadata(
        principal_id="p",
        key_id="cpk_" + "0" * 32,
        origin=Origin.REMOTE,
        scopes=frozenset({"read"}),
        label="remote",
        issued_at=1000.0,
        expires_at=1000.0 + span,
        revoked_at=None,
    )
    assert key_operator._inherited_lifetime(key) == expected


@pytest.mark.parametrize(
    "seconds,text",
    [(0, "0s"), (59, "59s"), (60, "1m"), (3599, "59m"), (3600, "1h 0m"), (90061, "1d 1h")],
)
def test_duration_formatting(seconds: float, text: str) -> None:
    assert key_operator._duration(seconds) == text


def test_cli_leaves_ttl_unset_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from esp_device_broker import cli

    seen: dict[str, Any] = {}

    def fake_manage(command: str, path: Path | None, **kwargs: Any) -> dict[str, object]:
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(cli, "manage_keys", fake_manage)
    monkeypatch.setattr("sys.argv", ["cardputer", "keys", "rotate", "--key-id", "cpk_" + "0" * 32])
    cli.main()
    assert seen["ttl_seconds"] is None


class ClockFactory(Factory):
    def __init__(self) -> None:
        super().__init__()
        self.now = 1_700_000_000.0

    def __call__(self, path: Path, *, create: bool = True) -> KeyRegistry:
        self.calls.append(create)
        return KeyRegistry(path, clock=lambda: self.now, random_bytes=self.random, create=create)


def test_list_adds_remaining_lifetime_and_warns_on_soon_expiring_keys(tmp_path: Path) -> None:
    factory = ClockFactory()
    path = tmp_path / "keys.sqlite3"
    registry = factory(path)
    long = registry.issue("long", Origin.REMOTE, ttl_seconds=30 * 86400)
    soon = registry.issue("soon", Origin.REMOTE, ttl_seconds=30 * 86400)
    short = registry.issue("short", Origin.REMOTE, ttl_seconds=60)
    gone = registry.issue("gone", Origin.REMOTE, ttl_seconds=30 * 86400)
    registry.revoke(gone.metadata.key_id)
    factory.now += 28 * 86400 - 3 * 3600  # "soon" has 2d 3h left; "short" expired
    # Short-lived keys expiring within 3 days never warn.
    hour = registry.issue("hour", Origin.REMOTE)
    brief = registry.issue("brief", Origin.REMOTE, ttl_seconds=2 * 86400)
    long_after = registry.issue("long", Origin.REMOTE, ttl_seconds=30 * 86400)
    registry.revoke(long.metadata.key_id)
    factory.now += 120
    warnings = io.StringIO()
    listed = run(
        "list",
        path,
        input_stream=io.StringIO(),
        output_stream=io.StringIO(),
        registry_factory=factory,
        warning_stream=warnings,
    )
    entries = {
        entry["key_id"]: entry
        for entry in listed["keys"]  # type: ignore[attr-defined]
    }
    entries = {
        name: entries[issued.metadata.key_id]
        for name, issued in {
            "long": long_after,
            "soon": soon,
            "short": short,
            "gone": gone,
            "hour": hour,
            "brief": brief,
        }.items()
    }
    assert entries["long"]["remaining"] == "expires in 29d 23h"
    assert entries["soon"]["remaining"] == "expires in 2d 2h"
    assert entries["hour"]["remaining"] == "expires in 58m"
    assert entries["brief"]["remaining"] == "expires in 1d 23h"
    assert entries["short"]["remaining"] == "expired"
    assert entries["gone"]["remaining"] == "revoked"
    # Existing fields are unchanged; "remaining" is the only addition.
    assert set(entries["long"]) == {
        "principal_id",
        "key_id",
        "origin",
        "scopes",
        "label",
        "issued_at",
        "expires_at",
        "revoked_at",
        "remaining",
    }
    assert entries["long"]["expires_at"] == long_after.metadata.expires_at
    text = warnings.getvalue()
    assert text == (
        f"Warning: key {soon.metadata.key_id} (soon) expires in 2d 2h. "
        "Rotate it before expiry to keep access to its builds/backups.\n"
    )
    for issued in (long, soon, short, gone, hour, brief, long_after):
        assert issued.token not in json.dumps(listed) + text


def test_list_warning_failure_does_not_fail_listing(tmp_path: Path) -> None:
    class Broken(io.StringIO):
        def write(self, text: str) -> int:
            raise OSError("synthetic")

    factory = ClockFactory()
    path = tmp_path / "keys.sqlite3"
    factory(path).issue("soon", Origin.REMOTE, ttl_seconds=30 * 86400)
    factory.now += 28 * 86400  # 2 days left: this key warns
    listed = run("list", path, registry_factory=factory, warning_stream=Broken())
    assert listed["keys"][0]["remaining"] == "expires in 2d 0h"  # type: ignore[index]
