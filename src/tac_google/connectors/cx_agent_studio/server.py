"""FastAPI server for CX Agent Studio voice — ConversationRelay or S2S.

`TACFastAPIServer.voice_channel` only accepts `VoiceChannel`, and
`VoiceS2SChannel` isn't one (it just exposes the same
`handle_incoming_call`/`handle_websocket` shape). This subclass accepts
either type and dispatches on `isinstance`: a `VoiceChannel` goes to
`TACFastAPIServer` as usual; a `VoiceS2SChannel` gets its own routes
registered here instead.

It also adds `/health/live` and `/health/ready`, and a `start()` that drains live calls
on SIGTERM instead of letting uvicorn close them straight away.
"""

from __future__ import annotations

import asyncio
import signal
import sys
import time
from types import FrameType
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Request, Response, WebSocket
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from tac.channels.messaging import MessagingChannel
from tac.channels.voice import VoiceChannel
from tac.core.logging import get_logger
from tac.core.tac import TAC
from tac.models.voice import TwiMLRequest
from tac.server import (
    FastAPIWebSocketAdapter,
    TACServerConfig,
    build_http_signature_dependency,
    build_websocket_signature_dependency,
)
from tac.server.fastapi_server import TACFastAPIServer
from uvicorn.main import STARTUP_FAILURE

from tac_google.connectors.cx_agent_studio.voice_s2s.channel import VoiceS2SChannel

logger = get_logger(__name__)

DEFAULT_DRAIN_TIMEOUT = 8.0
"""Seconds `start()` waits for live calls after SIGTERM. Cloud Run sends SIGKILL
10 s after SIGTERM, so calls still open at the limit get the remaining ~2 s for
their end-of-call cleanup (closing the CES session, `on_conversation_ended`)."""

# "Try again later". Sent before the handshake completes, so uvicorn answers the
# client with HTTP 403.
_WS_CLOSE_TRY_AGAIN_LATER = 1013


class CXAgentStudioFastAPIServer(TACFastAPIServer):
    """`TACFastAPIServer` plus support for native speech-to-speech voice.

    Args:
        tac: TAC instance.
        voice_channel: Pass a `VoiceChannel` for ConversationRelay voice, a
            `VoiceS2SChannel` for native speech-to-speech voice, or None for
            no voice channel at all.
        messaging_channels: Messaging channels (SMS, etc.), e.g.
            `[connector.sms, connector.chat]`.
        config: `TACServerConfig`, same as `TACFastAPIServer`.
        app: Existing `FastAPI` app to register routes onto, same as
            `TACFastAPIServer`.
        drain_timeout: Seconds to wait for live calls to end after SIGTERM
            before uvicorn shuts down and closes them. Defaults to 8, which
            leaves time inside Cloud Run's fixed 10 s between SIGTERM and SIGKILL
            for calls closed at the limit to run their end-of-call cleanup.

    Health checks:

    - `GET /health/live` returns 200 while the process is up.
    - `GET /health/ready` returns 200 while serving, and 503 once the server
      is draining.

    The paths avoid a trailing `z` (as in `/healthz`): Cloud Run reserves some
    paths ending in `z` and answers them itself, so they never reach the app.

    Shutdown: `start()` handles SIGTERM itself. It marks the server as draining,
    refuses new WebSockets on every route (the handshake fails with HTTP 403),
    keeps serving HTTP so webhooks for live calls still land, and waits up to
    `drain_timeout` for open WebSockets to close before uvicorn shuts down. A
    second SIGTERM, or SIGINT, shuts down at once.
    """

    def __init__(
        self,
        tac: TAC,
        voice_channel: VoiceChannel | VoiceS2SChannel | None = None,
        messaging_channels: list[MessagingChannel] | None = None,
        config: TACServerConfig | None = None,
        app: FastAPI | None = None,
        drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
    ) -> None:
        if drain_timeout < 0:
            raise ValueError(f"drain_timeout must not be negative, got {drain_timeout}.")
        self.drain_timeout = drain_timeout
        self._draining = False
        self._active_websockets = 0

        self.voice_s2s_channel: VoiceS2SChannel | None = None
        crelay_voice_channel: VoiceChannel | None = None

        if isinstance(voice_channel, VoiceS2SChannel):
            self.voice_s2s_channel = voice_channel
        elif isinstance(voice_channel, VoiceChannel):
            crelay_voice_channel = voice_channel
        elif voice_channel is not None:
            raise TypeError(
                f"voice_channel must be a VoiceChannel, a VoiceS2SChannel, or None — "
                f"got {type(voice_channel).__name__}."
            )

        for c in messaging_channels or []:
            if not isinstance(c, MessagingChannel):
                raise TypeError(
                    "messaging_channels must contain MessagingChannel instances, got "
                    f"{type(c).__name__}. If you're passing a connector's optional "
                    "channel attribute (e.g. connector.rcs, connector.whatsapp), those "
                    "are None when the channel isn't configured — filter them out."
                )

        super().__init__(
            tac=tac,
            voice_channel=crelay_voice_channel,
            messaging_channels=messaging_channels,
            config=config,
            app=app,
        )
        # Added to the public `self.app` after `TACFastAPIServer.__init__` rather than by
        # overriding its private `_register_routes`, whose signature changes between
        # TAC releases.
        self._register_drain_routes()
        self._register_s2s_routes(tac)

    @property
    def draining(self) -> bool:
        """Whether the server has started draining and refuses new WebSockets."""
        return self._draining

    @property
    def active_websockets(self) -> int:
        """Number of WebSocket connections currently open, on any route."""
        return self._active_websockets

    async def drain(self) -> None:
        """Stop taking WebSockets, then wait for open ones to close.

        Returns once no WebSocket is open, or after `drain_timeout` seconds,
        whichever comes first. HTTP routes keep serving throughout.
        """
        self._draining = True
        deadline = time.monotonic() + self.drain_timeout
        if self._active_websockets:
            logger.info(
                f"Draining: waiting up to {self.drain_timeout:.1f} s for "
                f"{self._active_websockets} open WebSocket(s)"
            )
        while self._active_websockets and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if self._active_websockets:
            logger.warning(
                f"Drain timed out with {self._active_websockets} WebSocket(s) still open; "
                "they will be closed"
            )

    def start(self) -> None:
        """Start uvicorn serving `self.app`, draining live calls on SIGTERM."""
        logger.info(f"Starting TAC FastAPI Server on {self.config.host}:{self.config.port}")
        # Mirrors what `uvicorn.run()` does around `Server.run()`.
        server = self._build_uvicorn_server()
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        if not server.started:
            sys.exit(STARTUP_FAILURE)

    def _build_uvicorn_server(self) -> _DrainingUvicornServer:
        config = uvicorn.Config(
            self.app,
            host=self.config.host,
            port=self.config.port,
            log_level="info",
            access_log=False,
        )
        return _DrainingUvicornServer(config, self)

    def _register_drain_routes(self) -> None:
        app = self.app
        app.add_middleware(_WebSocketGate, server=self)

        @app.get("/health/live")
        async def health_live() -> JSONResponse:
            """Liveness: the process is up."""
            return JSONResponse({"status": "ok"})

        @app.get("/health/ready")
        async def health_ready() -> JSONResponse:
            """Readiness: 503 once the server is draining."""
            if self._draining:
                return JSONResponse({"status": "draining"}, status_code=503)
            return JSONResponse({"status": "ok"})

    def _register_s2s_routes(self, tac: TAC) -> None:
        if self.voice_s2s_channel is None:
            return

        app = self.app
        vc = self.voice_s2s_channel
        http_sig = build_http_signature_dependency(tac.config.auth_token)
        ws_sig = build_websocket_signature_dependency(tac.config.auth_token)

        @app.post(self.config.twiml_path, dependencies=[Depends(http_sig)])
        async def s2s_twiml(request: Request) -> Response:
            """Generate TwiML that connects the call to Twilio Media Streams."""
            form = await request.form()
            form_dict = {k: v for k, v in form.items() if isinstance(v, str)}
            xml = await vc.handle_incoming_call(twiml_request=TwiMLRequest.from_form(form_dict))
            return Response(content=xml, media_type="application/xml")

        @app.websocket(tac.config.voice_websocket_path)
        async def s2s_media_stream(websocket: WebSocket, _: None = Depends(ws_sig)) -> None:
            """Bridge the call's Twilio Media Streams connection to CES BidiRunSession."""
            await vc.handle_websocket(FastAPIWebSocketAdapter(websocket))


class _WebSocketGate:
    """ASGI middleware that counts open WebSockets and refuses new ones while draining."""

    def __init__(self, app: ASGIApp, server: CXAgentStudioFastAPIServer) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return
        if self.server._draining:
            await receive()
            await send({"type": "websocket.close", "code": _WS_CLOSE_TRY_AGAIN_LATER})
            return
        self.server._active_websockets += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.server._active_websockets -= 1


class _DrainingUvicornServer(uvicorn.Server):
    """uvicorn server that drains `CXAgentStudioFastAPIServer` before exiting on SIGTERM.

    Stock uvicorn closes every WebSocket with code 1012 within a fraction of a
    second of SIGTERM, which drops live calls.
    """

    def __init__(self, config: uvicorn.Config, server: CXAgentStudioFastAPIServer) -> None:
        super().__init__(config)
        self._tac_server = server
        self._loop: asyncio.AbstractEventLoop | None = None
        self._drain_requested = False
        self._drain_task: asyncio.Task[None] | None = None

    async def serve(self, sockets: Any = None) -> None:
        self._loop = asyncio.get_running_loop()
        await super().serve(sockets)

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if sig != signal.SIGTERM or self._drain_requested or self._loop is None:
            super().handle_exit(sig, frame)
            return
        self._drain_requested = True
        # Signal handlers run between bytecodes on the loop's thread, so hand off
        # to the loop rather than create the task here.
        self._loop.call_soon_threadsafe(self._start_drain, sig)

    def _start_drain(self, sig: int) -> None:
        self._drain_task = asyncio.ensure_future(self._drain_then_exit(sig))

    async def _drain_then_exit(self, sig: int) -> None:
        try:
            await self._tac_server.drain()
        finally:
            super().handle_exit(sig, None)
