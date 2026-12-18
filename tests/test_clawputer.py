import asyncio
import base64
import json

import pytest
from test_device_observation_integration import (  # noqa: F401
    PRINCIPAL,
    execute,
    http_observation,
    rpc,
    running,
    validate_prepared,
)
from test_serial_observation import device

from esp_device_broker.broker import BrokerError
from esp_device_broker.clawputer import exchange
from esp_device_broker.models import AcquireRequest, Origin, PrepareRequest
from esp_device_broker.models import TestName as Action
from esp_device_broker.serial_backend import SerialFailure


def plan(env, source="1+2"):
    if env.broker.session is None:
        env.broker.acquire(
            AcquireRequest(owner=Origin.LOCAL, lease_seconds=300), principal_id=PRINCIPAL
        )
    return env.broker.prepare(
        PrepareRequest(
            session=env.broker.session.capability,
            job_id="js-check",
            test=Action.CLAWPUTER,
            javascript=source,
        )
    )


def connect(port, reply=True):
    port.reset_input_buffer = port.chunks.clear

    def write(data):
        port.writes.append(data)
        if data == b"\nDISPLAY_STATE\n":
            port.chunks.append(b'noise\nCPJSON:{"tag":"DISPLAY_STATE","version":"test"}\n')
        elif reply:
            port.chunks.extend(
                [
                    b'CPJSON:{"tag":"EVAL_B64","ok":true,',
                    b'"output":"3","stdout":"private_marker"}\n',
                ]
            )
        return len(data)

    port.write = write


async def test_private_eval(tmp_path):
    async with running(tmp_path, wire=b'CPJSON:{"tag":"EVAL_B64","output":"old"}\n') as env:
        with pytest.raises(BrokerError):
            plan(env)
        cfg = env.backend.config.model_copy(
            update={"protocol": "raw-serial", "allow_clawputer_eval": True}
        )
        env.backend.config = cfg
        env.broker.settings = env.broker.settings.model_copy(update={"serial": cfg})
        connect(env.port)
        code = "1+2 /* source_marker */"
        p = plan(env, code)
        assert "source_marker" not in json.dumps(p)
        validate_prepared(env, p)
        assert not env.port.writes
        req = await execute(env, p)
        assert env.broker.job("js-check")["state"] == "succeeded", env.broker.job("js-check")
        result = env.broker.read_device_logs("js-check", PRINCIPAL)
        assert "output: 3" in result["logs"]
        assert "old" not in result["logs"]
        assert env.port.writes == [
            b"\nDISPLAY_STATE\n",
            b"EVAL_B64 " + base64.b64encode(code.encode()) + b"\n",
        ]
        env.broker.execute(req)
        assert len(env.port.writes) == 2
        assert env.port.is_open is False
    for f in tmp_path.rglob("*.sqlite3"):
        assert b"source_marker" not in f.read_bytes() and b"private_marker" not in f.read_bytes()


@pytest.mark.parametrize("cancel", [True, False])
def test_cancel_before_send_and_timeout(cancel):
    backend, port, _ = device(clock_step=1, incoming=[])
    connect(port, False)
    with pytest.raises(SerialFailure):
        exchange(port, backend.clock, b"1+2", lambda: not cancel or not port.writes)
    assert len(port.writes) == (1 if cancel else 2)


async def test_mcp_eval(http_observation):  # noqa: F811
    env = http_observation
    backend = env.broker.backend
    backend.config = backend.config.model_copy(
        update={"protocol": "raw-serial", "allow_clawputer_eval": True}
    )
    connect(env.port)

    env.broker.settings = env.broker.settings.model_copy(update={"serial": backend.config})

    async def call(tool, token=None, **request):
        return (await rpc(env, tool, request, token=token))["structuredContent"]

    opened = await call("session", action="open", owner="remote_mcp", lease_seconds=120)
    args = dict(kind="clawputer_eval", job_id="calc", session=opened["session"])
    assert not (await call("submit", **args))["ok"]
    assert not (await call("submit", **args, javascript="文" * 200))["ok"]
    prepared = await call("submit", **args, javascript="1+2")
    assert prepared["ok"], prepared
    assert (
        await call("execute", op="run", session=opened["session"], plan_hash=prepared["plan_hash"])
    )["ok"]
    await asyncio.wait_for(env.broker.queue.join(), timeout=5)
    query = dict(view="logs", stream="device", job_id="calc")
    assert "stdout: private_marker" in (await call("status", **query))["logs"]
    assert "private_marker" not in str(
        await call("status", token=env.keys["reader"].token, **query)
    )


def test_source_cache_expiry_and_binding():
    backend, port, _ = device()
    cache = backend.js_sources
    digest = cache.stage("1+2")
    assert cache.resolve(digest) == b"1+2"
    with pytest.raises(ValueError):
        cache.resolve("a" * 64)
    port.clock.now += 301
    with pytest.raises(ValueError):
        cache.resolve(digest)


def test_partial_write_never_retried():
    backend, port, _ = device(incoming=[])
    connect(port)
    original = port.write

    def short(data):
        written = original(data)
        return written - 1 if data.startswith(b"EVAL_B64") else written

    port.write = short
    with pytest.raises(SerialFailure):
        exchange(port, backend.clock, b"1+2", lambda: True)
    assert len(port.writes) == 2


def test_missing_firmware_reply_prevents_eval():
    backend, port, _ = device(clock_step=1, incoming=[])
    port.reset_input_buffer = port.chunks.clear
    port.write = lambda data: port.writes.append(data) or len(data)
    with pytest.raises(SerialFailure):
        exchange(port, backend.clock, b"1+2", lambda: True)
    assert port.writes == [b"\nDISPLAY_STATE\n"]
