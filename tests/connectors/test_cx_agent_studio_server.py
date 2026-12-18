"""CXAgentStudioFastAPIServer's routes, health checks and shutdown drain on a real app."""

import asyncio
import logging
import signal
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from tac import TACConfig
from twilio.request_validator import RequestValidator

from tac_google.connectors.cx_agent_studio.server import CXAgentStudioFastAPIServer
from tac_google.connectors.cx_agent_studio.voice_s2s.channel import VoiceS2SChannel

AUTH_TOKEN = "test_auth_token"
CONFIGURED_NUMBER = "+15555550100"
TWIML_URL = "http://testserver/twiml"


def _make_server(**kwargs: Any) -> CXAgentStudioFastAPIServer:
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
    return CXAgentStudioFastAPIServer(tac=tac, voice_channel=channel, **kwargs)


@pytest.fixture
def server() -> CXAgentStudioFastAPIServer:
    return _make_server()


@pytest.fixture
def client(server: CXAgentStudioFastAPIServer) -> Iterator[TestClient]:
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


class TestHealthChecks:
    def test_liveness_is_ok(self, client):
        resp = client.get("/health/live")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_readiness_is_ok_while_serving(self, client):
        resp = client.get("/health/ready")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    def test_readiness_is_503_while_draining_but_liveness_stays_ok(self, server, client):
        asyncio.run(server.drain())
        resp = client.get("/health/ready")
        assert resp.status_code == 503
        assert resp.json() == {"status": "draining"}
        assert client.get("/health/live").status_code == 200


class _HeldWebSocket:
    """Drives one WebSocket through the app's ASGI interface and holds it open."""

    def __init__(self, server: CXAgentStudioFastAPIServer, path: str) -> None:
        self.release = asyncio.Event()
        self.accepted = asyncio.Event()

        @server.app.websocket(path)
        async def hold(websocket: WebSocket) -> None:
            await websocket.accept()
            await self.release.wait()
            await websocket.close()

        async def receive() -> dict[str, Any]:
            if not hasattr(self, "_connected"):
                self._connected = True
                return {"type": "websocket.connect"}
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "websocket.accept":
                self.accepted.set()

        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "scheme": "ws",
            "query_string": b"",
            "headers": [],
            "subprotocols": [],
        }
        self.task = asyncio.ensure_future(server.app(scope, receive, send))


class TestDrain:
    def test_new_websocket_is_refused_while_draining(self, server, client):
        asyncio.run(server.drain())
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/ws"):
                pass
        assert excinfo.value.code == 1013

    def test_websockets_on_custom_routes_are_refused_too(self, server, client):
        @server.app.websocket("/custom")
        async def custom(websocket: WebSocket) -> None:
            await websocket.accept()

        asyncio.run(server.drain())
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/custom"):
                pass
        assert excinfo.value.code == 1013

    @pytest.mark.asyncio
    async def test_drain_waits_for_active_calls_to_end(self):
        server = _make_server(drain_timeout=5)
        call = _HeldWebSocket(server, "/hold")
        await asyncio.wait_for(call.accepted.wait(), 1)
        assert server.active_websockets == 1

        drain = asyncio.ensure_future(server.drain())
        await asyncio.sleep(0.2)
        assert server.draining
        assert not drain.done()

        call.release.set()
        await asyncio.wait_for(drain, 1)
        await asyncio.wait_for(call.task, 1)
        assert server.active_websockets == 0

    @pytest.mark.asyncio
    async def test_drain_gives_up_after_the_timeout(self):
        server = _make_server(drain_timeout=0.2)
        call = _HeldWebSocket(server, "/hold")
        await asyncio.wait_for(call.accepted.wait(), 1)

        await asyncio.wait_for(server.drain(), 1)
        assert server.active_websockets == 1

        call.release.set()
        await asyncio.wait_for(call.task, 1)

    @pytest.mark.asyncio
    async def test_drain_logs_through_tac_logging(self, caplog):
        server = _make_server(drain_timeout=0.2)
        call = _HeldWebSocket(server, "/hold")
        await asyncio.wait_for(call.accepted.wait(), 1)

        with caplog.at_level(logging.INFO, logger="tac"):
            await asyncio.wait_for(server.drain(), 1)
        drain_records = [r for r in caplog.records if "Drain" in r.getMessage()]
        assert [r.levelno for r in drain_records] == [logging.INFO, logging.WARNING]
        assert all(r.name.startswith("tac.") for r in drain_records)

        call.release.set()
        await asyncio.wait_for(call.task, 1)

    def test_drain_timeout_must_not_be_negative(self):
        with pytest.raises(ValueError):
            _make_server(drain_timeout=-1)


class TestSignals:
    """`start()` drains on SIGTERM before uvicorn begins its own shutdown."""

    @staticmethod
    async def _serving(server: CXAgentStudioFastAPIServer) -> tuple[Any, asyncio.Future[None]]:
        uv = server._build_uvicorn_server()

        async def fake_serve(self: Any, sockets: Any = None) -> None:
            while not self.should_exit:
                await asyncio.sleep(0.01)

        with patch("uvicorn.Server.serve", fake_serve):
            task = asyncio.ensure_future(uv.serve())
            await asyncio.sleep(0)
        return uv, task

    @pytest.mark.asyncio
    async def test_sigterm_drains_active_calls_before_uvicorn_exits(self):
        server = _make_server(drain_timeout=5)
        call = _HeldWebSocket(server, "/hold")
        await asyncio.wait_for(call.accepted.wait(), 1)
        uv, serving = await self._serving(server)

        uv.handle_exit(signal.SIGTERM, None)
        await asyncio.sleep(0.2)
        assert server.draining
        assert not uv.should_exit

        call.release.set()
        await asyncio.wait_for(serving, 1)
        assert uv.should_exit

    @pytest.mark.asyncio
    async def test_sigint_exits_without_draining(self):
        server = _make_server(drain_timeout=5)
        uv, serving = await self._serving(server)

        uv.handle_exit(signal.SIGINT, None)
        await asyncio.wait_for(serving, 1)
        assert not server.draining

    @pytest.mark.asyncio
    async def test_second_sigterm_skips_the_rest_of_the_drain(self):
        server = _make_server(drain_timeout=5)
        call = _HeldWebSocket(server, "/hold")
        await asyncio.wait_for(call.accepted.wait(), 1)
        uv, serving = await self._serving(server)

        uv.handle_exit(signal.SIGTERM, None)
        await asyncio.sleep(0.1)
        uv.handle_exit(signal.SIGTERM, None)
        await asyncio.wait_for(serving, 1)

        call.release.set()
        await asyncio.wait_for(call.task, 1)

    @pytest.mark.asyncio
    async def test_back_to_back_sigterms_exit_at_once(self):
        server = _make_server(drain_timeout=5)
        call = _HeldWebSocket(server, "/hold")
        await asyncio.wait_for(call.accepted.wait(), 1)
        uv, serving = await self._serving(server)

        uv.handle_exit(signal.SIGTERM, None)
        uv.handle_exit(signal.SIGTERM, None)
        await asyncio.wait_for(serving, 1)

        call.release.set()
        await asyncio.wait_for(call.task, 1)

    def test_ctrl_c_returns_from_start_without_a_traceback(self, server):
        def interrupted_run(self: Any, sockets: Any = None) -> None:
            self.started = True
            raise KeyboardInterrupt

        with patch("uvicorn.Server.run", interrupted_run):
            server.start()

    def test_start_exits_with_3_when_the_server_never_started(self, server):
        def failed_startup(self: Any, sockets: Any = None) -> None:
            self.started = False

        with patch("uvicorn.Server.run", failed_startup), pytest.raises(SystemExit) as exc:
            server.start()
        assert exc.value.code == 3

    def test_uvicorn_server_uses_the_configured_host_and_port(self, server):
        uv = server._build_uvicorn_server()
        assert uv.config.host == server.config.host
        assert uv.config.port == server.config.port
