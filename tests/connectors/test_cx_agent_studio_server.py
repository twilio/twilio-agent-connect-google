"""CXAgentStudioFastAPIServer's speech-to-speech routes on a real app."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from tac import TACConfig
from twilio.request_validator import RequestValidator

from tac_google.connectors.cx_agent_studio.server import CXAgentStudioFastAPIServer
from tac_google.connectors.cx_agent_studio.voice_s2s.channel import VoiceS2SChannel

AUTH_TOKEN = "test_auth_token"
CONFIGURED_NUMBER = "+15555550100"
TWIML_URL = "http://testserver/twiml"


@pytest.fixture
def client() -> Iterator[TestClient]:
    # A stand-in TAC with a real config: constructing TAC calls the Twilio API.
    tac = Mock(
        config=TACConfig(
            account_sid="AC" + "0" * 32,
            auth_token=AUTH_TOKEN,
            api_key="SK" + "0" * 32,
            api_secret="secret",
            conversation_configuration_id="conv_configuration_x",
            phone_number=CONFIGURED_NUMBER,
            voice_public_domain="voice.example",
        ),
        trigger_error=AsyncMock(),
    )
    with patch(
        "tac_google.connectors.cx_agent_studio.voice_s2s.channel.google.auth.default",
        return_value=(Mock(), "p"),
    ):
        channel = VoiceS2SChannel(tac=tac, agent_id="projects/p/locations/us/apps/a")
    server = CXAgentStudioFastAPIServer(tac=tac, voice_channel=channel)
    yield TestClient(server.app)


def _signed_twiml(client: TestClient, form: dict[str, str]):  # type: ignore[no-untyped-def]
    signature = RequestValidator(AUTH_TOKEN).compute_signature(TWIML_URL, form)
    return client.post("/twiml", data=form, headers={"X-Twilio-Signature": signature})


class TestSignatureValidation:
    def test_twiml_rejects_missing_signature(self, client):
        resp = client.post("/twiml", data={"CallSid": "CA1", "To": CONFIGURED_NUMBER})
        assert resp.status_code == 403

    def test_twiml_rejects_invalid_signature(self, client):
        resp = client.post(
            "/twiml",
            data={"CallSid": "CA1", "To": CONFIGURED_NUMBER},
            headers={"X-Twilio-Signature": "invalid"},
        )
        assert resp.status_code == 403

    def test_twiml_accepts_valid_signature(self, client):
        resp = _signed_twiml(client, {"CallSid": "CA1", "To": CONFIGURED_NUMBER})
        assert resp.status_code == 200
        assert "wss://voice.example/ws" in resp.text

    @pytest.mark.parametrize("headers", [{}, {"X-Twilio-Signature": "invalid"}])
    def test_unsigned_media_stream_websocket_is_refused(self, client, headers):
        with pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)) as excinfo:
            with client.websocket_connect("/ws", headers=headers):
                pass
        # TAC 2.8+ refuses at the handshake with HTTP 403; older TAC accepts, then closes 1008.
        refusal = excinfo.value
        if isinstance(refusal, WebSocketDenialResponse):
            assert refusal.status_code == 403
        else:
            assert refusal.code == 1008


class TestDialedNumber:
    def test_signed_call_to_unconfigured_number_is_rejected(self, client):
        resp = _signed_twiml(client, {"CallSid": "CA1", "To": "+15555550199"})
        assert resp.status_code == 200
        assert "<Reject" in resp.text
        assert "<Connect" not in resp.text
