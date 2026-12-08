"""Launch the loopback-only read-only Web Console (proxied behind mcp-gateway)."""

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn

from . import client_environment
from .broker_link import canonical_broker_port
from .config import Settings, WebUISettings, load_settings
from .webui import BrokerReader, create_webui_app

logger = logging.getLogger("esp_device_broker.webui")


class LaunchError(ValueError):
    """A fixed public reason code; never carries paths or credentials."""


@dataclass(frozen=True)
class Prepared:
    settings: Settings
    webui: WebUISettings
    broker: client_environment.ClientEnvironment = field(repr=False)


def prepare(config: Path) -> Prepared:
    try:
        settings = load_settings(config)
    except (OSError, ValueError):
        raise LaunchError("webui_config_invalid") from None
    webui = settings.webui
    if webui is None or webui.mode == "off":
        raise LaunchError("webui_config_missing")
    if webui.port == settings.port:
        raise LaunchError("webui_port_conflict")
    try:
        broker = client_environment.load_client_environment(webui.broker_env_file)
    except client_environment.ClientEnvironmentError:
        raise LaunchError("webui_broker_env_invalid") from None
    if canonical_broker_port(broker.url) != settings.port:
        raise LaunchError("webui_broker_port_mismatch")
    return Prepared(settings, webui, broker)


async def check_broker_key(reader: BrokerReader) -> None:
    status, payload = await reader.get("/operator/state")
    if status != 200 or payload.get("ok") is not True:
        rejected = payload.get("error") == "broker_key_rejected"
        raise LaunchError("webui_broker_key_rejected" if rejected else "webui_broker_unavailable")
    probed = await reader.probe("/operator/images")
    if probed is None:
        raise LaunchError("webui_broker_unavailable")
    if probed != 403:
        raise LaunchError("webui_broker_key_not_read_only")


def run(config: Path) -> int:
    try:
        prepared = prepare(config)
    except LaunchError as error:
        print(str(error), file=sys.stderr)
        return 1

    base_url = f"http://127.0.0.1:{prepared.settings.port}"

    async def _preflight() -> None:
        probe_reader = BrokerReader(base_url, prepared.broker.token)
        try:
            await check_broker_key(probe_reader)
        finally:
            await probe_reader.aclose()

    try:
        asyncio.run(_preflight())
    except LaunchError as error:
        print(str(error), file=sys.stderr)
        return 1

    reader = BrokerReader(base_url, prepared.broker.token)
    app, _ = create_webui_app(prepared.webui, reader)
    print(f"webui_local_listening http://127.0.0.1:{prepared.webui.port}")

    try:
        uvicorn.run(app, host="127.0.0.1", port=prepared.webui.port, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        asyncio.run(reader.aclose())
    return 0
