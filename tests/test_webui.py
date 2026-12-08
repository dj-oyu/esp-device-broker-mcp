"""Tests for the Tailnet / local-only read-only Web Console (no Google OIDC, no Funnel)."""

from pathlib import Path

import httpx2
import pytest

from esp_device_broker.config import WebUISettings
from esp_device_broker.webui import BrokerReader, create_webui_app


class FakeBroker(BrokerReader):
    def __init__(self, token: str = "cpk_" + "a" * 32 + "." + "b" * 64) -> None:
        super().__init__("http://127.0.0.1:8765", token)
        self.state_payload: dict = {"ok": True, "backend": "mock", "sessions": [], "waiters": []}
        self.timeline_payload: dict = {"ok": True, "cards": []}

    async def get(self, path: str):
        if path == "/operator/state":
            return 200, self.state_payload
        if path == "/operator/timeline":
            return 200, self.timeline_payload
        return 404, {"ok": False}

    async def post(self, path: str, body: dict):
        return 200, {"ok": True, "job_id": body.get("job_id"), "lines": ["hello"]}


@pytest.mark.asyncio
async def test_webui_serves_index_and_state_without_google_login(tmp_path: Path):
    env_file = tmp_path / "webui.env"
    settings = WebUISettings(port=8771, broker_env_file=env_file, mode="local")
    broker = FakeBroker()
    app, ui = create_webui_app(settings, broker)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:8771"
    ) as client:
        r = await client.get("/")
        assert r.status_code == 200
        assert ui._csrf in r.text

        st = await client.get("/api/state")
        assert st.status_code == 200 and st.json()["ok"] is True

        # POST /api/job-logs requires CSRF token
        denied = await client.post("/api/job-logs", json={"job_id": "j1"})
        assert denied.status_code == 403

        ok = await client.post(
            "/api/job-logs",
            json={"job_id": "j1"},
            headers={"x-csrf-token": ui._csrf},
        )
        assert ok.status_code == 200 and ok.json()["ok"] is True

        # Credential redaction defense-in-depth
        broker.state_payload = {"ok": True, "leak": broker.credential}
        leaked = await client.get("/api/state")
        assert leaked.status_code == 502 and leaked.json()["error"] == "response_withheld"
