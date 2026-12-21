"""CXAgentStudioFastAPIServer's routes, health checks and shutdown drain on a real app."""

import asyncio
import logging
import signal
import socket
import time
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import websockets
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from tac import TACConfig
from twilio.request_validator import RequestValidator
from websockets.asyncio.client import connect as ws_connect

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

    def test_default_drain_leaves_time_for_end_of_call_cleanup_before_sigkill(self, server):
        cloud_run_sigkill_after = 10
        assert cloud_run_sigkill_after - server.drain_timeout >= 1.5


async def _wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@pytest.fixture
def reraised_signals() -> Iterator[list[int]]:
    """Catch the SIGTERM uvicorn re-raises after a graceful shutdown.

    Without this, it would reach the test process's default handler and kill it.
    """
    received: list[int] = []
    previous = signal.signal(signal.SIGTERM, lambda sig, frame: received.append(sig))
    yield received
    signal.signal(signal.SIGTERM, previous)


class TestRealUvicornServer:
    """Runs uvicorn's real serve loop and shutdown on a free port.

    Only OS signal delivery is skipped: tests call `handle_exit` directly.
    """

    @staticmethod
    async def _serve(
        server: CXAgentStudioFastAPIServer,
    ) -> tuple[Any, asyncio.Task[None], str]:
        @server.app.websocket("/echo")
        async def echo(websocket: WebSocket) -> None:
            await websocket.accept()
            try:
                while True:
                    await websocket.send_text(await websocket.receive_text())
            except WebSocketDisconnect:
                pass

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        uv = server._build_uvicorn_server()
        serving = asyncio.ensure_future(uv.serve(sockets=[sock]))
        await _wait_until(lambda: uv.started or serving.done())
        assert uv.started
        return uv, serving, f"127.0.0.1:{port}"

    @pytest.mark.asyncio
    async def test_sigterm_keeps_a_live_call_and_http_up_until_the_call_ends(
        self, reraised_signals
    ):
        server = _make_server(drain_timeout=30)
        uv, serving, addr = await self._serve(server)

        async with ws_connect(f"ws://{addr}/echo") as call, httpx.AsyncClient() as http:
            await call.send("before")
            assert await asyncio.wait_for(call.recv(), 5) == "before"

            uv.handle_exit(signal.SIGTERM, None)
            await _wait_until(lambda: server.draining)

            ready = await http.get(f"http://{addr}/health/ready", timeout=5)
            live = await http.get(f"http://{addr}/health/live", timeout=5)
            assert (ready.status_code, live.status_code) == (503, 200)

            with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
                async with ws_connect(f"ws://{addr}/echo", open_timeout=5):
                    pass
            assert refused.value.response.status_code == 403

            await call.send("during drain")
            assert await asyncio.wait_for(call.recv(), 5) == "during drain"
            assert not serving.done()

        await asyncio.wait_for(serving, 10)
        assert reraised_signals == [signal.SIGTERM]

    @pytest.mark.asyncio
    async def test_call_still_open_at_the_drain_limit_is_closed_with_1012(self, reraised_signals):
        server = _make_server(drain_timeout=0.5)
        uv, serving, addr = await self._serve(server)

        async with ws_connect(f"ws://{addr}/echo") as call:
            await call.send("hello")
            assert await asyncio.wait_for(call.recv(), 5) == "hello"

            started = time.monotonic()
            uv.handle_exit(signal.SIGTERM, None)
            with pytest.raises(websockets.exceptions.ConnectionClosed) as closed:
                await asyncio.wait_for(call.recv(), 10)
            assert time.monotonic() - started >= 0.5
            assert closed.value.rcvd is not None
            assert closed.value.rcvd.code == 1012

        await asyncio.wait_for(serving, 10)
        assert reraised_signals == [signal.SIGTERM]

    @pytest.mark.asyncio
    async def test_second_sigterm_mid_drain_closes_the_call_and_exits_at_once(
        self, reraised_signals
    ):
        server = _make_server(drain_timeout=30)
        uv, serving, addr = await self._serve(server)

        async with ws_connect(f"ws://{addr}/echo") as call:
            await call.send("hello")
            assert await asyncio.wait_for(call.recv(), 5) == "hello"

            uv.handle_exit(signal.SIGTERM, None)
            await _wait_until(lambda: server.draining)
            started = time.monotonic()
            uv.handle_exit(signal.SIGTERM, None)

            with pytest.raises(websockets.exceptions.ConnectionClosed) as closed:
                await asyncio.wait_for(call.recv(), 5)
            assert closed.value.rcvd is not None
            assert closed.value.rcvd.code == 1012

        await asyncio.wait_for(serving, 5)
        assert time.monotonic() - started < 5
        # Like stock uvicorn, it re-raises every SIGTERM it caught.
        assert reraised_signals == [signal.SIGTERM, signal.SIGTERM]
        # The abandoned drain returns once the closed call is gone.
        await asyncio.wait_for(uv._drain_task, 5)
