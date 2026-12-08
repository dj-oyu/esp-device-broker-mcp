"""Real operator HTTP clients retain only fixed refusal diagnostics."""

import json

import httpx2
import pytest

from esp_device_broker.operator_client import OperatorClient, OperatorClientError, safe_refusal

TOKEN = "synthetic-private-token"
URL = "http://127.0.0.1:8765/mcp"
CODES = (
    "not_authorized",
    "expired",
    "local_operator_required",
)


@pytest.mark.parametrize("value", [TOKEN, {}, None])
def test_unknown_refusal_is_generic(value):
    assert safe_refusal({"ok": False, "error": value, "body": TOKEN}) == {"ok": False}
    assert safe_refusal({"ok": True, "error": "not_authorized"}) == {"ok": False}


@pytest.mark.parametrize("code", [*CODES, TOKEN])
def test_sync_client_preserves_fixed_refusal_without_server_fields(monkeypatch, code):
    original = httpx2.Client
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(200, json={"ok": False, "error": code, "detail": TOKEN})

    monkeypatch.setattr(
        httpx2,
        "Client",
        lambda **kwargs: original(**kwargs, transport=httpx2.MockTransport(handler)),
    )
    result = OperatorClient(URL, TOKEN)._request(
        "POST", "/operator/job-logs", {"job_id": "job"}, allow_refusal=True
    )
    assert result == ({"ok": False, "error": code} if code in CODES else {"ok": False})
    assert len(requests) == 1 and requests[0].url.path == "/operator/job-logs"
    assert TOKEN not in json.dumps(result)


@pytest.mark.parametrize(
    "status,code", [(401, "authentication_required"), (403, "local_operator_required")]
)
def test_sync_http_denial_uses_status_without_parsing_body(monkeypatch, status, code):
    original = httpx2.Client
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(status, content=("not JSON " + TOKEN).encode())

    monkeypatch.setattr(
        httpx2,
        "Client",
        lambda **kwargs: original(**kwargs, transport=httpx2.MockTransport(handler)),
    )
    client = OperatorClient(URL, TOKEN)
    assert client._request("GET", "/operator/images", allow_refusal=True) == {
        "ok": False,
        "error": code,
    }
    with pytest.raises(OperatorClientError, match="authentication failed"):
        client.state()
    assert len(requests) == 2  # One explicit read each; no retry.



