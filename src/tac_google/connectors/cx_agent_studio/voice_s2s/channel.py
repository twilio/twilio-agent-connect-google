"""Native speech-to-speech (S2S) voice channel for CX Agent Studio (CES).

Bridges raw call audio between Twilio Media Streams and CES's
`BidiRunSession`. CES does its own speech recognition/synthesis, and audio
flows continuously with no discrete text turns — unlike `VoiceChannel`
(Twilio ConversationRelay), where Twilio does the STT/TTS.

Since there's no discrete turn, TAC's turn callbacks don't apply here;
`process_webhook`/`send_response` are no-ops just to satisfy `BaseChannel`'s
abstract interface.

Supports neither Conversation Orchestrator nor Conversation Memory for voice,
unlike `VoiceChannel` which supports both.

Dialed number: a call whose dialed number (`To`) is not one of the configured
numbers (`TWILIO_PHONE_NUMBER` or `TWILIO_PHONE_NUMBERS`) is answered with
`<Reject/>`. SIP (`sip:`) and Twilio Client (`client:`) calls are not checked. The
session carries no agent number.

Escalation: when the agent ends the session with `session_escalated`, the call is
transferred to the Studio flow in `TWILIO_STUDIO_HANDOFF_FLOW_SID` (the same flow
TAC's voice handoff uses). Without it, the call hangs up and `TAC.on_error` is told.
"""

from __future__ import annotations

import asyncio
import audioop
import base64
import inspect
import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
from tac.channels.base import BaseChannel
from tac.channels.websocket_protocol import WebSocketDisconnectError, WebSocketProtocol
from tac.core.analytics import track_event
from tac.core.logging import get_logger
from tac.core.tac import TAC
from tac.models.session import ConversationSession
from tac.models.voice import TwiMLRequest
from tac.tools.handoff import studio_voice_handoff_url
from tac.utils.redaction import mask_phone
from twilio.twiml.voice_response import VoiceResponse

from tac_google.connectors._errors import describe_error
from tac_google.connectors.cx_agent_studio.voice_s2s.config import VoiceS2SConfig

if TYPE_CHECKING:
    from twilio.rest import Client

logger = get_logger(__name__)

# TAC 2.8 changed `track_event`'s second argument from the account SID to the config.
_TRACK_EVENT_TAKES_CONFIG = "config" in inspect.signature(track_event).parameters

_CES_WSS_HOST = "ces.googleapis.com"

# CES accepts MULAW directly too, but that produced garbled audio and
# sluggish barge-in in testing. LINEAR16 works; rates confirmed empirically
# against a captured live-call sample.
_AGENT_AUDIO_ENCODING = "LINEAR16"
_AGENT_INPUT_SAMPLE_RATE = 16000
_AGENT_OUTPUT_SAMPLE_RATE = 48000
_TWILIO_AUDIO_SAMPLE_RATE = 8000

# Twilio buffers/plays outbound media asynchronously, so closing the stream
# right after sending the last chunk can cut it off. This <Connect>-scoped
# mark name lets us wait for Twilio's playback-complete echo before hanging
# up on endSession. The echo arrives once everything queued before the mark
# has played, so the timeout only needs to outlast a long farewell.
_END_OF_CALL_MARK_NAME = "end_of_call"
_END_OF_CALL_MARK_TIMEOUT_S = 15

# CES can send the rest of the agent's reply after endSession. It streams audio
# faster than real time, so a 1 s gap means the reply is complete; the cap
# bounds the hangup if CES never goes quiet.
_END_SESSION_DRAIN_IDLE_S = 1.0
_END_SESSION_DRAIN_MAX_S = 10.0
# The transfer runs before the call's cleanup, which a stalled request would hold
# up indefinitely: the Twilio SDK sets no timeout by default.
_TWILIO_REST_TIMEOUT_S = 10.0

# SIP and Twilio Client calls address the agent with a URI, not a phone number,
# so the configured phone numbers can't vouch for them either way.
_NON_PHONE_ADDRESS_PREFIXES = ("sip:", "client:")


def _is_unconfigured_dialed_number(dialed: str | None, phone_numbers: list[str]) -> bool:
    if not dialed or dialed.lower().startswith(_NON_PHONE_ADDRESS_PREFIXES):
        return False
    return dialed not in phone_numbers


def _is_escalation(end_session: Any) -> bool:
    if not isinstance(end_session, dict):
        return False
    metadata = end_session.get("metadata")
    return isinstance(metadata, dict) and metadata.get("session_escalated") is True


def _extract_path_segment(resource_name: str, segment: str) -> str | None:
    """Extract the value following `segment` in a slash-delimited resource name."""
    parts = resource_name.split("/")
    try:
        idx = parts.index(segment)
    except ValueError:
        return None
    return parts[idx + 1] if idx + 1 < len(parts) else None


class VoiceS2SChannel(BaseChannel):
    """
    Native speech-to-speech voice channel for a CX Agent Studio (CES) agent.

    Args:
        tac: TAC instance (used only for conversation lifecycle bookkeeping —
            see module docstring).
        agent_id: The CES agent (app) resource name, e.g.
            `projects/<project>/locations/<location>/apps/<app-id>`.
        config: Voice S2S channel configuration (VoiceS2SConfig or dict).
            If None, uses default configuration (no deployment_id).
    """

    def __init__(
        self,
        tac: TAC,
        agent_id: str,
        config: VoiceS2SConfig | dict[str, Any] | None = None,
    ) -> None:
        super().__init__(tac, memory_mode="never")

        if not tac.config.phone_numbers:
            raise ValueError(
                "phone_number(s) is required for the VoiceS2S channel. "
                "Set TWILIO_PHONE_NUMBER / TWILIO_PHONE_NUMBERS or "
                "provide phone_number / phone_numbers in TACConfig."
            )

        # Owned here rather than inherited: BaseChannel stopped providing session
        # storage in the SDK (only VoiceChannel keeps it), and S2S has no
        # Conversation Orchestrator behind it to report the lifecycle for us.
        self._conversations: dict[str, ConversationSession] = {}
        self._twilio_client: Client | None = None

        if isinstance(config, dict):
            config = VoiceS2SConfig(**config)
        elif config is None:
            config = VoiceS2SConfig()
        self.config = config

        self.agent_id = agent_id.rstrip("/")
        self.deployment_id = config.deployment_id

        self._location = _extract_path_segment(self.agent_id, "locations") or "us"
        self._project_id = _extract_path_segment(self.agent_id, "projects")

        self._credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )

        logger.debug(
            "VoiceS2SChannel initialized",
            agent_id=self.agent_id,
            deployment_id=self.deployment_id,
        )

    def get_channel_name(self) -> str:
        return "VOICE_S2S"

    def _start_conversation(self, conv_id: str) -> ConversationSession:
        """Track a new session for a call, or return the existing one."""
        existing = self._conversations.get(conv_id)
        if existing is not None:
            return existing

        session = ConversationSession(
            conversation_id=conv_id,
            call_sid=None,
            profile_id=None,
            channel=self.get_channel_name(),
            profile=None,
            author_info=None,
            ai_agent_info=None,
        )
        self._conversations[conv_id] = session

        logger.info(
            f"CONVERSATION | Started {self.get_channel_name()} conversation",
            conversation_id=conv_id,
        )
        track_event(
            "Conversation Started",
            self._analytics_identity(),
            channel=self._telemetry_channel,
            conversation_id=conv_id,
            has_profile_id=False,
        )
        return session

    async def _end_conversation(self, conv_id: str) -> None:
        """Release a call's session and fire `on_conversation_ended`. Idempotent."""
        session = self._conversations.pop(conv_id, None)
        if session is None:
            return

        # Measured before the callback, which is application-owned and may be slow.
        duration_ms = int((datetime.now() - session.started_at).total_seconds() * 1000)

        try:
            await self.tac.trigger_conversation_ended(session)
        except Exception as e:
            logger.error(
                "Error in conversation ended callback",
                conversation_id=conv_id,
                error_type=type(e).__name__,
            )

        track_event(
            "Conversation Ended",
            self._analytics_identity(),
            channel=self._telemetry_channel,
            conversation_id=conv_id,
            duration_ms=duration_ms,
        )

        logger.debug(
            "Ended conversation",
            conversation_id=conv_id,
            channel=self.get_channel_name(),
        )

    def _analytics_identity(self) -> Any:
        config = self.tac.config
        return config if _TRACK_EVENT_TAKES_CONFIG else config.account_sid

    async def handle_incoming_call(
        self,
        websocket_url: str | None = None,
        twiml_request: TwiMLRequest | None = None,
    ) -> str:
        """Generate TwiML that connects the call to Twilio Media Streams.

        Unlike ConversationRelay, this carries raw audio — CES does its own
        speech recognition/synthesis over `BidiRunSession`.

        TODO: only `websocket_url` is configurable right now. We'll likely
        want to expose more `<Stream>`/`<Connect>` TwiML options later (e.g.
        `name`, `status_callback`, custom `<Parameter>`s) — see
        `VoiceChannel`'s layered `TwiMLOptions` for the pattern to follow.

        Args:
            websocket_url: Per-call override for the WebSocket URL, supplied
                by the *host* (the code owning the route — e.g. a custom
                server) for transport facts this channel can't derive, such
                as a per-call affinity token. Takes precedence over the
                `TACConfig.voice_public_domain`-derived default.
            twiml_request: The incoming Twilio voice webhook. When its dialed
                number (`To`) is a phone number outside `TACConfig.phone_numbers`,
                the call is answered with `<Reject/>` and reported through
                `TAC.on_error` with `dropped_inbound`.
        """
        if twiml_request is not None and _is_unconfigured_dialed_number(
            twiml_request.to_number, self.tac.config.phone_numbers
        ):
            return await self._reject_unconfigured_call(
                twiml_request.call_sid, twiml_request.to_number
            )

        if websocket_url is not None:
            resolved_websocket_url = websocket_url
        elif self.tac.config.voice_public_domain:
            resolved_websocket_url = (
                f"wss://{self.tac.config.voice_public_domain}{self.tac.config.voice_websocket_path}"
            )
        else:
            raise ValueError(
                "handle_incoming_call needs a WebSocket URL. Set TWILIO_VOICE_PUBLIC_DOMAIN "
                "(or TACConfig.voice_public_domain)."
            )

        response = VoiceResponse()
        connect = response.connect()
        connect.stream(url=resolved_websocket_url)
        return str(response)

    async def _reject_unconfigured_call(self, call_sid: str | None, dialed: str | None) -> str:
        reason = "Rejected inbound call to a number not in the configured phone_numbers"
        logger.error(reason, call_sid=call_sid, dialed=mask_phone(dialed))
        await self.tac.trigger_error(
            RuntimeError(reason),
            {"call_sid": call_sid, "channel": "VOICE", "dropped_inbound": True},
        )
        response = VoiceResponse()
        response.reject()
        return str(response)

    def _get_twilio_client(self) -> Client:
        if self._twilio_client is None:
            from twilio.http.http_client import TwilioHttpClient
            from twilio.rest import Client

            self._twilio_client = Client(
                self.tac.config.api_key,
                self.tac.config.api_secret,
                self.tac.config.account_sid,
                http_client=TwilioHttpClient(timeout=_TWILIO_REST_TIMEOUT_S),
            )
        return self._twilio_client

    async def _transfer_to_handoff_flow(self, call_sid: str) -> None:
        """Redirect a live call to the Studio handoff flow.

        Must run while the media stream is still open: once it closes, Twilio runs
        the TwiML after `<Connect>`, and there is none, so the caller is hung up.
        """
        flow_sid = self.tac.config.studio_handoff_flow_sid
        if not flow_sid:
            reason = (
                "CES escalated the call but TWILIO_STUDIO_HANDOFF_FLOW_SID is not set, "
                "so the call was hung up instead of transferred"
            )
            logger.error(reason, call_sid=call_sid)
            await self.tac.trigger_error(
                RuntimeError(reason), {"call_sid": call_sid, "channel": "VOICE"}
            )
            return

        url = studio_voice_handoff_url(self.tac.config.account_sid, flow_sid)
        try:
            await asyncio.to_thread(
                self._get_twilio_client().calls(call_sid).update, url=url, method="POST"
            )
        except Exception as e:
            logger.error(
                "Failed to transfer the escalated call to the Studio handoff flow",
                call_sid=call_sid,
                error=describe_error(e),
            )
            await self.tac.trigger_error(e, {"call_sid": call_sid, "channel": "VOICE"})
            return
        logger.info("Transferred the escalated call to the Studio handoff flow", call_sid=call_sid)

    def _config_message(self, session: str) -> dict[str, Any]:
        config: dict[str, Any] = {
            "session": session,
            "inputAudioConfig": {
                "audioEncoding": _AGENT_AUDIO_ENCODING,
                "sampleRateHertz": _AGENT_INPUT_SAMPLE_RATE,
            },
            "outputAudioConfig": {
                "audioEncoding": _AGENT_AUDIO_ENCODING,
                "sampleRateHertz": _AGENT_OUTPUT_SAMPLE_RATE,
            },
        }
        if self.deployment_id:
            config["deployment"] = self.deployment_id
        return {"config": config}

    async def _get_access_token(self) -> str:
        """Return a valid access token, refreshing only if the cached one has expired.

        No lock needed: concurrent calls share ``self._credentials``, and a
        redundant refresh from two calls racing at expiry is harmless.
        """

        def refresh() -> str:
            if not self._credentials.valid:
                self._credentials.refresh(GoogleAuthRequest())
            token = self._credentials.token
            if token is None:
                raise RuntimeError("Google credentials refreshed but no access token was set.")
            return str(token)

        return await asyncio.to_thread(refresh)

    async def handle_websocket(self, websocket: WebSocketProtocol) -> None:
        """Bridge one call's Twilio Media Streams connection to a CES
        `BidiRunSession` websocket for the lifetime of the call.

        Opens the CES connection once Twilio's `start` event arrives (the
        CES session id is derived from the Twilio call sid), then runs
        Twilio→CES and CES→Twilio concurrently until either side ends the
        call — the first to finish cancels the other.

        - **Barge-in**: on CES's `interruptionSignal`, Twilio's buffered agent
          audio is cleared and the agent-audio resampler restarts.
        - **End of session**: on `endSession` (top-level or in `sessionOutput`),
          audio CES still sends is played, then the call hangs up once Twilio
          confirms playback finished (up to 15 s). Interruptions are ignored
          from then on.
        - **Escalation**: if `endSession.metadata.session_escalated` is true, the
          same playback wait runs, then the call is transferred to the Studio
          handoff flow before the stream closes.
        """
        await websocket.accept()
        logger.debug("Media stream WebSocket accepted")

        conv_id: str | None = None
        stream_sid: str | None = None
        ces_ws: Any = None
        twilio_to_ces_state: Any = None
        ces_to_twilio_state: Any = None
        ces_ready = asyncio.Event()
        ces_ending = asyncio.Event()
        twilio_ended = asyncio.Event()
        playback_flushed = asyncio.Event()
        transfer_task: asyncio.Task[None] | None = None

        async def forward_twilio_to_ces() -> None:
            nonlocal conv_id, stream_sid, ces_ws, twilio_to_ces_state
            while True:
                data = await websocket.receive_json()
                event = data.get("event")

                if event == "start":
                    start = data.get("start") or {}
                    stream_sid = start.get("streamSid")
                    call_sid = start.get("callSid")
                    if not call_sid:
                        logger.warning(
                            "Media stream 'start' missing callSid", stream_sid=stream_sid
                        )
                        continue

                    conv_id = call_sid
                    self._start_conversation(conv_id)

                    token = await self._get_access_token()
                    headers = {"Authorization": f"Bearer {token}"}
                    if self._project_id:
                        headers["X-Goog-User-Project"] = self._project_id

                    import websockets

                    session = f"{self.agent_id}/sessions/{call_sid}"
                    bidi_run_session_url = (
                        f"wss://{_CES_WSS_HOST}/ws/google.cloud.ces.v1.SessionService/"
                        f"BidiRunSession/locations/{self._location}"
                    )
                    ces_ws = await websockets.connect(
                        bidi_run_session_url,
                        max_size=2**22,
                        additional_headers=headers,
                    )
                    await ces_ws.send(json.dumps(self._config_message(session)))
                    # Without a kickstart, the agent stays silent until the caller speaks.
                    kickstart_message: dict[str, Any]
                    if self.config.welcome_greeting:
                        kickstart_message = {
                            "realtimeInput": {"text": self.config.welcome_greeting}
                        }
                    else:
                        kickstart_message = {"realtimeInput": {"event": {"event": "session_start"}}}
                    await ces_ws.send(json.dumps(kickstart_message))
                    ces_ready.set()
                    logger.info(
                        "CES BidiRunSession connected",
                        conversation_id=conv_id,
                        session=session,
                    )

                elif event == "media":
                    # After endSession CES may close its socket, and a send would then fail
                    # this task and cancel the farewell.
                    if ces_ws is None or ces_ending.is_set():
                        continue
                    payload = (data.get("media") or {}).get("payload")
                    if not payload:
                        continue
                    mulaw_audio = base64.b64decode(payload)
                    linear_audio = audioop.ulaw2lin(mulaw_audio, 2)
                    resampled, twilio_to_ces_state = audioop.ratecv(
                        linear_audio,
                        2,
                        1,
                        _TWILIO_AUDIO_SAMPLE_RATE,
                        _AGENT_INPUT_SAMPLE_RATE,
                        twilio_to_ces_state,
                    )
                    await ces_ws.send(
                        json.dumps(
                            {"realtimeInput": {"audio": base64.b64encode(resampled).decode()}}
                        )
                    )

                elif event == "stop":
                    logger.info("Twilio media stream stopped", conversation_id=conv_id)
                    return

                elif event == "mark":
                    if (data.get("mark") or {}).get("name") == _END_OF_CALL_MARK_NAME:
                        playback_flushed.set()

                else:
                    logger.debug("Ignoring media stream event", event=event)

        async def forward_ces_to_twilio() -> None:
            nonlocal ces_to_twilio_state, transfer_task
            await ces_ready.wait()
            from websockets.exceptions import ConnectionClosed

            loop = asyncio.get_running_loop()
            messages = aiter(ces_ws)
            drain_deadline: float | None = None
            escalated = False
            while True:
                # On Python < 3.12, wait_for can swallow the cancel sent once Twilio's side ends.
                if twilio_ended.is_set():
                    break
                try:
                    if drain_deadline is None:
                        message = await anext(messages)
                    else:
                        remaining = drain_deadline - loop.time()
                        if remaining <= 0:
                            break
                        message = await asyncio.wait_for(
                            anext(messages), timeout=min(_END_SESSION_DRAIN_IDLE_S, remaining)
                        )
                except (StopAsyncIteration, asyncio.TimeoutError):
                    break
                except ConnectionClosed:
                    # Any close after endSession still lets the farewell play out.
                    if drain_deadline is None:
                        raise
                    break
                data = json.loads(message)
                session_output = data.get("sessionOutput") or {}

                if "endSession" in data or "endSession" in session_output:
                    if drain_deadline is None:
                        escalated = _is_escalation(
                            data.get("endSession", session_output.get("endSession"))
                        )
                        logger.info(
                            "CES ended the S2S session",
                            conversation_id=conv_id,
                            session_escalated=escalated,
                        )
                        drain_deadline = loop.time() + _END_SESSION_DRAIN_MAX_S
                        ces_ending.set()
                    continue

                if "interruptionSignal" in data:
                    # Ignored while ending so a caller's noise can't cut off the farewell.
                    if drain_deadline is None:
                        # The resampler's filter history belongs to the purged audio.
                        ces_to_twilio_state = None
                        if stream_sid:
                            await websocket.send_text(
                                json.dumps({"event": "clear", "streamSid": stream_sid})
                            )
                    continue

                audio_b64 = session_output.get("audio")
                if not audio_b64 or not stream_sid:
                    continue

                agent_audio = base64.b64decode(audio_b64)
                resampled, ces_to_twilio_state = audioop.ratecv(
                    agent_audio,
                    2,
                    1,
                    _AGENT_OUTPUT_SAMPLE_RATE,
                    _TWILIO_AUDIO_SAMPLE_RATE,
                    ces_to_twilio_state,
                )
                mulaw_audio = audioop.lin2ulaw(resampled, 2)
                await websocket.send_text(
                    json.dumps(
                        {
                            "event": "media",
                            "streamSid": stream_sid,
                            "media": {"payload": base64.b64encode(mulaw_audio).decode()},
                        }
                    )
                )

            if drain_deadline is not None and stream_sid and not twilio_ended.is_set():
                await websocket.send_text(
                    json.dumps(
                        {
                            "event": "mark",
                            "streamSid": stream_sid,
                            "mark": {"name": _END_OF_CALL_MARK_NAME},
                        }
                    )
                )
                try:
                    await asyncio.wait_for(
                        playback_flushed.wait(), timeout=_END_OF_CALL_MARK_TIMEOUT_S
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Timed out waiting for Twilio to confirm playback before hanging up",
                        conversation_id=conv_id,
                    )

            if escalated and conv_id and not twilio_ended.is_set():
                # Twilio stops the stream as soon as it accepts the redirect, which
                # cancels this task; shielding lets the outcome still be reported.
                transfer_task = asyncio.create_task(self._transfer_to_handoff_flow(conv_id))
                await asyncio.shield(transfer_task)

        try:
            twilio_task = asyncio.create_task(forward_twilio_to_ces())
            twilio_task.add_done_callback(lambda _: twilio_ended.set())
            ces_task = asyncio.create_task(forward_ces_to_twilio())
            done, pending = await asyncio.wait(
                {twilio_task, ces_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    logger.error(
                        "VoiceS2SChannel task failed",
                        conversation_id=conv_id,
                        error=describe_error(exc),
                    )
        except WebSocketDisconnectError:
            logger.info("Media stream WebSocket disconnected", conversation_id=conv_id)
        finally:
            if transfer_task is not None:
                await transfer_task
            if ces_ws is not None:
                await ces_ws.close()
            try:
                await websocket.close()
            except Exception:
                pass
            if conv_id:
                await self._end_conversation(conv_id)

    async def process_webhook(
        self, webhook_data: dict[str, Any], idempotency_token: str | None = None
    ) -> None:
        """Not used — S2S has no Conversation Orchestrator text-turn webhook."""
        logger.debug("process_webhook is a no-op for VoiceS2SChannel")

    async def send_response(
        self,
        conversation_id: str,
        response: Any,
        role: str | None = None,
    ) -> None:
        """Not used — audio is forwarded directly inside `handle_websocket`,
        there's no discrete turn to push a response for."""
        raise NotImplementedError(
            "VoiceS2SChannel exchanges audio directly over the media-stream "
            "websocket; send_response is not used."
        )
