"""Tests for VoiceS2SChannel and CXAgentStudioFastAPIServer's voice dispatch."""

import asyncio
import audioop
import base64
import inspect
import json
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from tac.channels.messaging import MessagingChannel
from tac.channels.websocket_protocol import WebSocketDisconnectError
from tac.core.analytics import track_event as tac_track_event
from tac.core.logging import get_logger
from tac.models.voice import TwiMLRequest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from tac_google.connectors.cx_agent_studio.server import CXAgentStudioFastAPIServer
from tac_google.connectors.cx_agent_studio.voice_s2s import channel as channel_module
from tac_google.connectors.cx_agent_studio.voice_s2s.channel import (
    VoiceS2SChannel,
    _extract_path_segment,
)
from tac_google.connectors.cx_agent_studio.voice_s2s.config import VoiceS2SConfig

CHANNEL_MODULE = "tac_google.connectors.cx_agent_studio.voice_s2s.channel"


def make_bare_channel(deployment_id: str | None = None) -> VoiceS2SChannel:
    """Builds a VoiceS2SChannel without __init__ (avoids google.auth.default())."""
    channel = VoiceS2SChannel.__new__(VoiceS2SChannel)
    channel.agent_id = "projects/p/locations/us/apps/a"
    channel.config = VoiceS2SConfig(deployment_id=deployment_id)
    channel.deployment_id = deployment_id
    channel._location = "us"
    channel._project_id = "p"
    channel._conversations = {}
    channel.logger = get_logger(VoiceS2SChannel.__module__)
    channel.tac = SimpleNamespace(
        config=SimpleNamespace(account_sid="ACtest", studio_handoff_flow_sid=None),
        trigger_conversation_ended=AsyncMock(),
        trigger_error=AsyncMock(),
    )
    channel._twilio_client = None
    channel._get_access_token = AsyncMock(return_value="test-token")  # type: ignore[method-assign]
    return channel


class FakeTwilioWebSocket:
    """Fake WebSocketProtocol driven by a scripted queue of inbound events.

    By default it disconnects once the script runs out. With `stay_open` it waits
    instead, like a live call, and with `echo_marks` it echoes each `mark` it is
    sent, as Twilio does once the audio queued before it has played.
    """

    def __init__(
        self,
        incoming_events: list[dict],
        *,
        stay_open: bool = False,
        echo_marks: bool = False,
    ) -> None:
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        for event in incoming_events:
            self._queue.put_nowait(event)
        self._stay_open = stay_open
        self._echo_marks = echo_marks
        self.sent: list[dict] = []
        self.accepted = False
        self.closed = False

    async def accept(self) -> None:
        self.accepted = True

    async def receive_json(self) -> dict:
        if self._queue.empty() and not self._stay_open:
            raise WebSocketDisconnectError()
        return await self._queue.get()

    async def send_text(self, data: str) -> None:
        message = json.loads(data)
        self.sent.append(message)
        if self._echo_marks and message.get("event") == "mark":
            self._queue.put_nowait(
                {"event": "mark", "streamSid": message["streamSid"], "mark": message["mark"]}
            )

    async def close(self) -> None:
        self.closed = True


class FakeCesWebSocket:
    """Fake CES BidiRunSession websocket: an async-iterable message queue.

    Once the queue runs out it raises `close_error` if given, else ends iteration
    (a clean close), unless `stay_open` keeps it waiting.
    """

    def __init__(
        self,
        incoming_messages: list[dict],
        *,
        stay_open: bool = False,
        message_delay_s: float = 0,
        close_error: Exception | None = None,
    ) -> None:
        self._queue = list(incoming_messages)
        self._stay_open = stay_open
        self._close_error = close_error
        self._message_delay_s = message_delay_s
        self.sent: list[dict] = []
        self.closed = False

    def __aiter__(self) -> "FakeCesWebSocket":
        return self

    async def __anext__(self) -> str:
        if not self._queue:
            if self._stay_open:
                await asyncio.Event().wait()
            if self._close_error is not None:
                raise self._close_error
            raise StopAsyncIteration
        if self._message_delay_s:
            await asyncio.sleep(self._message_delay_s)
        return json.dumps(self._queue.pop(0))

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def close(self) -> None:
        self.closed = True


def make_media_event(payload: bytes) -> dict:
    return {
        "event": "media",
        "media": {"payload": base64.b64encode(payload).decode()},
    }


def make_ces_audio_message(payload: bytes) -> dict:
    return {"sessionOutput": {"audio": base64.b64encode(payload).decode()}}


class TestExtractPathSegment:
    def test_extracts_value_after_segment(self):
        assert _extract_path_segment("projects/p/locations/us/apps/a", "locations") == "us"
        assert _extract_path_segment("projects/p/locations/us/apps/a", "projects") == "p"

    def test_missing_segment_returns_none(self):
        assert _extract_path_segment("projects/p/apps/a", "locations") is None

    def test_segment_as_last_element_returns_none(self):
        assert _extract_path_segment("projects/p/locations", "locations") is None


class TestConfigMessage:
    def test_without_deployment_id(self):
        channel = make_bare_channel()
        message = channel._config_message("projects/p/locations/us/apps/a/sessions/s1")
        assert message == {
            "config": {
                "session": "projects/p/locations/us/apps/a/sessions/s1",
                "inputAudioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 16000},
                "outputAudioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 48000},
            }
        }

    def test_with_deployment_id_includes_deployment(self):
        channel = make_bare_channel(deployment_id="deployments/d1")
        message = channel._config_message("projects/p/locations/us/apps/a/sessions/s1")
        assert message["config"]["deployment"] == "deployments/d1"


class TestGetChannelName:
    def test_returns_voice_s2s(self):
        assert make_bare_channel().get_channel_name() == "VOICE_S2S"


class TestHandleIncomingCall:
    @pytest.mark.asyncio
    async def test_explicit_websocket_url_takes_precedence(self):
        channel = make_bare_channel()
        channel.tac = SimpleNamespace(config=SimpleNamespace(voice_public_domain="ignored.example"))
        twiml = await channel.handle_incoming_call(websocket_url="wss://override.example/ws")
        assert "wss://override.example/ws" in twiml
        assert "<Connect>" in twiml

    @pytest.mark.asyncio
    async def test_falls_back_to_configured_public_domain(self):
        channel = make_bare_channel()
        channel.tac = SimpleNamespace(
            config=SimpleNamespace(voice_public_domain="my.example", voice_websocket_path="/ws")
        )
        twiml = await channel.handle_incoming_call()
        assert "wss://my.example/ws" in twiml

    @pytest.mark.asyncio
    async def test_no_url_and_no_public_domain_raises(self):
        channel = make_bare_channel()
        channel.tac = SimpleNamespace(config=SimpleNamespace(voice_public_domain=None))
        with pytest.raises(ValueError, match="WebSocket URL"):
            await channel.handle_incoming_call()


class TestDialedNumberAllowList:
    CONFIGURED = "+15555550100"

    def make_channel(self) -> VoiceS2SChannel:
        channel = make_bare_channel()
        channel.tac = SimpleNamespace(
            config=SimpleNamespace(
                phone_numbers=[self.CONFIGURED],
                voice_public_domain="my.example",
                voice_websocket_path="/ws",
            ),
            trigger_error=AsyncMock(),
        )
        return channel

    @pytest.mark.asyncio
    async def test_call_to_unconfigured_number_is_rejected_and_reported(self):
        channel = self.make_channel()

        twiml = await channel.handle_incoming_call(
            twiml_request=TwiMLRequest(To="+15555550199", CallSid="CA1")
        )

        assert "<Reject" in twiml
        assert "<Connect" not in twiml
        channel.tac.trigger_error.assert_awaited_once()
        context = channel.tac.trigger_error.await_args.args[1]
        assert context["dropped_inbound"] is True
        assert context["call_sid"] == "CA1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dialed", [CONFIGURED, "sip:agent@example.com", "client:agent", None])
    async def test_configured_sip_client_or_missing_number_connects(self, dialed):
        channel = self.make_channel()

        twiml = await channel.handle_incoming_call(
            twiml_request=TwiMLRequest(To=dialed, CallSid="CA1")
        )

        assert "wss://my.example/ws" in twiml
        channel.tac.trigger_error.assert_not_awaited()

    def test_requires_configured_phone_numbers(self):
        tac = Mock()
        tac.config.phone_numbers = []
        with (
            patch(
                "tac_google.connectors.cx_agent_studio.voice_s2s.channel.google.auth.default",
                return_value=(Mock(), "p"),
            ),
            pytest.raises(ValueError, match="phone_number"),
        ):
            VoiceS2SChannel(tac=tac, agent_id="projects/p/locations/us/apps/a")


class TestNoOpChannelMethods:
    @pytest.mark.asyncio
    async def test_process_webhook_is_a_noop(self):
        channel = make_bare_channel()
        assert await channel.process_webhook({"any": "data"}) is None

    @pytest.mark.asyncio
    async def test_send_response_raises_not_implemented(self):
        channel = make_bare_channel()
        with pytest.raises(NotImplementedError):
            await channel.send_response("conv-1", "reply")


class TestSessionLifecycle:
    """The channel owns its session storage and reports the call lifecycle."""

    def test_init_creates_empty_session_store(self):
        with patch("google.auth.default", return_value=(Mock(), "p")):
            channel = VoiceS2SChannel(
                tac=SimpleNamespace(
                    config=SimpleNamespace(account_sid="ACtest", phone_numbers=["+15555550100"]),
                    # TAC 2.8+ channels bind their logger to the TAC's log fields.
                    _log_fields={},
                ),
                agent_id="projects/p/locations/us/apps/a",
            )

        assert channel._conversations == {}

    @pytest.mark.asyncio
    async def test_reports_conversation_started_and_ended(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [
                {"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}},
                {"event": "stop"},
            ]
        )
        ces_ws = FakeCesWebSocket([{"endSession": {}}])

        with (
            patch("websockets.connect", AsyncMock(return_value=ces_ws)),
            patch("tac_google.connectors.cx_agent_studio.voice_s2s.channel.track_event") as track,
        ):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        started, ended = track.call_args_list
        takes_config = "config" in inspect.signature(tac_track_event).parameters
        identity = channel.tac.config if takes_config else "ACtest"
        assert started.args == ("Conversation Started", identity)
        assert started.kwargs == {
            "channel": "voice_s2s",
            "conversation_id": "CA1",
            "has_profile_id": False,
        }
        assert ended.args == ("Conversation Ended", identity)
        assert ended.kwargs["channel"] == "voice_s2s"
        assert ended.kwargs["conversation_id"] == "CA1"
        assert isinstance(ended.kwargs["duration_ms"], int)
        assert channel._conversations == {}


class TestHandleWebsocket:
    """Exercises the Twilio<->CES media bridge in `handle_websocket`."""

    @pytest.mark.asyncio
    async def test_bidirectional_media_and_graceful_hangup(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [
                {"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}},
                make_media_event(b"\xff" * 160),  # caller audio (mulaw silence)
            ],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket(
            [
                make_ces_audio_message(b"\x00\x00" * 480),  # agent audio (linear16 silence)
                {"endSession": {}},
            ]
        )

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert twilio_ws.accepted
        assert twilio_ws.closed
        assert ces_ws.closed
        channel.tac.trigger_conversation_ended.assert_awaited_once()

        # Caller audio was resampled and forwarded to CES as realtimeInput.
        caller_audio_messages = [
            m for m in ces_ws.sent if "realtimeInput" in m and "audio" in m["realtimeInput"]
        ]
        assert len(caller_audio_messages) == 1

        # Agent audio came back as a Twilio "media" event.
        media_events = [m for m in twilio_ws.sent if m.get("event") == "media"]
        assert len(media_events) == 1
        assert media_events[0]["streamSid"] == "MZ1"

        # A "mark" was sent to Twilio before hanging up on endSession.
        mark_events = [m for m in twilio_ws.sent if m.get("event") == "mark"]
        assert len(mark_events) == 1
        assert mark_events[0]["mark"]["name"] == "end_of_call"

    @pytest.mark.asyncio
    async def test_barge_in_clears_twilio_buffered_audio(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [
                {"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}},
                {"event": "stop"},
            ]
        )
        ces_ws = FakeCesWebSocket([{"interruptionSignal": {}}])

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await channel.handle_websocket(twilio_ws)

        clear_events = [m for m in twilio_ws.sent if m.get("event") == "clear"]
        assert clear_events == [{"event": "clear", "streamSid": "MZ1"}]

    @pytest.mark.asyncio
    async def test_endsession_mark_ack_timeout_still_hangs_up(self):
        """If Twilio never echoes the mark back, the timeout fires and the
        call still ends instead of hanging forever."""
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
        )
        ces_ws = FakeCesWebSocket([{"endSession": {}}])

        with (
            patch("websockets.connect", AsyncMock(return_value=ces_ws)),
            patch(f"{CHANNEL_MODULE}._END_OF_CALL_MARK_TIMEOUT_S", 0.05),
        ):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["mark"]
        assert ces_ws.closed
        assert twilio_ws.closed

    @pytest.mark.asyncio
    async def test_barge_in_resets_agent_audio_resampler(self):
        """Audio after a barge-in is resampled from fresh state, so no filter
        history from the purged audio leaks into the next response."""
        purged = struct.pack("<487h", *([12000] * 487))
        after_barge_in = struct.pack("<480h", *range(-240, 240))
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
        )
        ces_ws = FakeCesWebSocket(
            [
                make_ces_audio_message(purged),
                {"interruptionSignal": {}},
                make_ces_audio_message(after_barge_in),
            ]
        )

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        def to_twilio(audio: bytes, state: object) -> tuple[bytes, object]:
            resampled, state = audioop.ratecv(audio, 2, 1, 48000, 8000, state)
            return audioop.lin2ulaw(resampled, 2), state

        _, state_after_purged = to_twilio(purged, None)
        fresh, _ = to_twilio(after_barge_in, None)
        carried_over, _ = to_twilio(after_barge_in, state_after_purged)
        assert fresh != carried_over  # the inputs are ones where state matters

        events = [m["event"] for m in twilio_ws.sent]
        assert events == ["media", "clear", "media"]
        assert base64.b64decode(twilio_ws.sent[2]["media"]["payload"]) == fresh

    @pytest.mark.asyncio
    async def test_nested_endsession_hangs_up_after_playback(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket([{"sessionOutput": {"endSession": {}}}], stay_open=True)

        with (
            patch("websockets.connect", AsyncMock(return_value=ces_ws)),
            patch(f"{CHANNEL_MODULE}._END_SESSION_DRAIN_IDLE_S", 0.05),
        ):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["mark"]
        assert twilio_ws.sent[0]["mark"]["name"] == "end_of_call"
        assert twilio_ws.closed
        assert ces_ws.closed

    @pytest.mark.asyncio
    async def test_audio_after_endsession_plays_before_hangup(self):
        """CES may send the farewell after endSession; it must reach the caller
        before the end-of-call mark."""
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket(
            [
                make_ces_audio_message(b"\x00\x00" * 480),
                {"endSession": {}},
                make_ces_audio_message(b"\x00\x00" * 480),
            ],
            stay_open=True,
        )

        with (
            patch("websockets.connect", AsyncMock(return_value=ces_ws)),
            patch(f"{CHANNEL_MODULE}._END_SESSION_DRAIN_IDLE_S", 0.05),
        ):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["media", "media", "mark"]
        assert twilio_ws.closed

    @pytest.mark.asyncio
    async def test_endsession_drain_is_capped_when_ces_keeps_sending(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket(
            [{"endSession": {}}] + [{"sessionOutput": {}}] * 10_000, message_delay_s=0.01
        )

        with (
            patch("websockets.connect", AsyncMock(return_value=ces_ws)),
            patch(f"{CHANNEL_MODULE}._END_SESSION_DRAIN_IDLE_S", 0.05),
            patch(f"{CHANNEL_MODULE}._END_SESSION_DRAIN_MAX_S", 0.2),
        ):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["mark"]
        assert twilio_ws.closed

    @pytest.mark.asyncio
    async def test_interruption_after_endsession_is_ignored(self):
        """Once the call is ending, a barge-in must not cut off the farewell."""
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket(
            [
                {"endSession": {}},
                {"interruptionSignal": {}},
                make_ces_audio_message(b"\x00\x00" * 480),
            ],
            stay_open=True,
        )

        with (
            patch("websockets.connect", AsyncMock(return_value=ces_ws)),
            patch(f"{CHANNEL_MODULE}._END_SESSION_DRAIN_IDLE_S", 0.05),
        ):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["media", "mark"]

    @pytest.mark.asyncio
    async def test_ces_closing_abnormally_after_endsession_still_plays_farewell(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket(
            [{"endSession": {}}, make_ces_audio_message(b"\x00\x00" * 480)],
            close_error=ConnectionClosedError(Close(1011, "internal error"), None),
        )

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["media", "mark"]
        assert twilio_ws.closed

    @pytest.mark.asyncio
    async def test_caller_audio_is_not_forwarded_after_endsession(self):
        """CES may close its socket after endSession, so sending caller audio to it
        could fail the call before the farewell plays."""
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )

        class CesThatHearsCallerAfterEnding(FakeCesWebSocket):
            async def __anext__(self) -> str:
                message = await super().__anext__()
                if "endSession" in json.loads(message):
                    twilio_ws._queue.put_nowait(make_media_event(b"\xff" * 160))
                return message

        ces_ws = CesThatHearsCallerAfterEnding([{"endSession": {}}])

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert not [m for m in ces_ws.sent if "audio" in m.get("realtimeInput", {})]
        assert [m["event"] for m in twilio_ws.sent] == ["mark"]

    def test_end_of_call_mark_timeout_covers_a_long_farewell(self):
        assert channel_module._END_OF_CALL_MARK_TIMEOUT_S == 15

    @pytest.mark.asyncio
    async def test_twilio_disconnect_before_start_cleans_up_without_conversation(self):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket([])  # disconnects immediately

        await channel.handle_websocket(twilio_ws)

        assert twilio_ws.accepted
        assert twilio_ws.closed
        channel.tac.trigger_conversation_ended.assert_not_awaited()


class FakeTwilioRestClient:
    """Records `calls(sid).update(...)` and whether the media stream was still open."""

    def __init__(
        self,
        twilio_ws: FakeTwilioWebSocket,
        error: Exception | None = None,
        *,
        stops_stream: bool = False,
    ) -> None:
        self._twilio_ws = twilio_ws
        self._error = error
        self._stops_stream = stops_stream
        self._loop = asyncio.get_running_loop()
        self.updates: list[tuple[str, dict, bool]] = []

    def calls(self, call_sid: str) -> SimpleNamespace:
        def update(**kwargs: object) -> None:
            self.updates.append((call_sid, kwargs, self._twilio_ws.closed))
            if self._stops_stream:
                # Twilio stops the media stream as soon as it accepts a redirect.
                self._loop.call_soon_threadsafe(
                    self._twilio_ws._queue.put_nowait, {"event": "stop"}
                )
                time.sleep(0.05)
            if self._error is not None:
                raise self._error

        return SimpleNamespace(update=update)


class TestEscalation:
    """`endSession` with `metadata.session_escalated` transfers the caller to the
    Studio handoff flow instead of hanging up."""

    STUDIO_URL = "https://webhooks.twilio.com/v1/Accounts/ACtest/Flows/FWtest?Trigger=incomingCall"

    def make_call(
        self, end_session_message: dict, *, flow_sid: str | None = "FWtest"
    ) -> tuple[VoiceS2SChannel, FakeTwilioWebSocket, FakeCesWebSocket, FakeTwilioRestClient]:
        channel = make_bare_channel()
        channel.tac.config.studio_handoff_flow_sid = flow_sid
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            stay_open=True,
            echo_marks=True,
        )
        ces_ws = FakeCesWebSocket([end_session_message, make_ces_audio_message(b"\x00\x00" * 480)])
        rest_client = FakeTwilioRestClient(twilio_ws)
        channel._twilio_client = rest_client
        return channel, twilio_ws, ces_ws, rest_client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "end_session_message",
        [
            {"endSession": {"metadata": {"session_escalated": True}}},
            {"sessionOutput": {"endSession": {"metadata": {"session_escalated": True}}}},
        ],
    )
    async def test_transfers_to_studio_after_the_prompt_plays(self, end_session_message):
        channel, twilio_ws, ces_ws, rest_client = self.make_call(end_session_message)

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        # The escalation prompt played and Twilio confirmed it before the transfer.
        assert [m["event"] for m in twilio_ws.sent] == ["media", "mark"]
        # Transferred while the stream was still open: closing it first hangs up.
        assert rest_client.updates == [("CA1", {"url": self.STUDIO_URL, "method": "POST"}, False)]
        assert twilio_ws.closed
        assert ces_ws.closed

    @pytest.mark.asyncio
    async def test_plain_end_session_hangs_up_without_transfer(self):
        channel, twilio_ws, ces_ws, rest_client = self.make_call(
            {"endSession": {"metadata": {"session_escalated": False}}}
        )

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert rest_client.updates == []
        assert twilio_ws.closed

    @pytest.mark.asyncio
    async def test_without_a_handoff_flow_reports_the_error_and_hangs_up(self):
        channel, twilio_ws, ces_ws, rest_client = self.make_call(
            {"endSession": {"metadata": {"session_escalated": True}}}, flow_sid=None
        )

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert rest_client.updates == []
        channel.tac.trigger_error.assert_awaited_once()
        error, context = channel.tac.trigger_error.await_args.args
        assert "TWILIO_STUDIO_HANDOFF_FLOW_SID" in str(error)
        assert context["call_sid"] == "CA1"
        assert twilio_ws.closed

    @pytest.mark.asyncio
    async def test_failed_transfer_reports_the_error_and_hangs_up(self):
        channel, twilio_ws, ces_ws, _ = self.make_call(
            {"endSession": {"metadata": {"session_escalated": True}}}
        )
        channel._twilio_client = FakeTwilioRestClient(twilio_ws, error=RuntimeError("boom"))

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        channel.tac.trigger_error.assert_awaited_once()
        assert twilio_ws.closed
        channel.tac.trigger_conversation_ended.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_transfer_outcome_is_reported_after_twilio_stops_the_stream(self):
        """Twilio stops the stream once it accepts the redirect, which ends the call's
        tasks; the transfer's result must still be logged and reported."""
        channel, twilio_ws, ces_ws, _ = self.make_call(
            {"endSession": {"metadata": {"session_escalated": True}}}
        )
        channel._twilio_client = FakeTwilioRestClient(
            twilio_ws, error=RuntimeError("boom"), stops_stream=True
        )

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        channel.tac.trigger_error.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_transfer_when_the_caller_hangs_up_before_ces_escalates(self):
        channel, _, ces_ws, _ = self.make_call(
            {"endSession": {"metadata": {"session_escalated": True}}}
        )
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}]
        )
        rest_client = FakeTwilioRestClient(twilio_ws)
        channel._twilio_client = rest_client
        ces_ws._message_delay_s = 0.05

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert rest_client.updates == []
        channel.tac.trigger_error.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mark_played", [False, True], ids=["mid-playback", "as-it-ends"])
    async def test_no_transfer_when_the_caller_hangs_up_during_the_prompt(self, mark_played):
        """The caller hangs up after CES escalated, while the prompt is playing."""
        channel, _, ces_ws, _ = self.make_call(
            {"endSession": {"metadata": {"session_escalated": True}}}
        )
        twilio_ws = _HangUpOnMarkWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}],
            mark_played=mark_played,
        )
        rest_client = FakeTwilioRestClient(twilio_ws)
        channel._twilio_client = rest_client

        with patch("websockets.connect", AsyncMock(return_value=ces_ws)):
            await asyncio.wait_for(channel.handle_websocket(twilio_ws), timeout=2)

        assert [m["event"] for m in twilio_ws.sent] == ["media", "mark"]
        assert rest_client.updates == []


class TestTwilioRestClient:
    def test_rest_requests_have_a_timeout(self):
        channel = make_bare_channel()
        channel.tac.config.api_key = "SKtest"
        channel.tac.config.api_secret = "secret"

        client = channel._get_twilio_client()

        assert client.http_client.timeout is not None
        assert 0 < client.http_client.timeout <= 10


class _HangUpOnMarkWebSocket(FakeTwilioWebSocket):
    """Sends `stop` once the end-of-call mark is sent, optionally right after echoing it."""

    def __init__(self, incoming_events: list[dict], *, mark_played: bool) -> None:
        super().__init__(incoming_events, stay_open=True)
        self._mark_played = mark_played

    async def send_text(self, data: str) -> None:
        await super().send_text(data)
        message = json.loads(data)
        if message.get("event") == "mark":
            if self._mark_played:
                self._queue.put_nowait(
                    {"event": "mark", "streamSid": message["streamSid"], "mark": message["mark"]}
                )
            self._queue.put_nowait({"event": "stop"})


class TestCXAgentStudioFastAPIServerVoiceDispatch:
    """Only the isinstance dispatch in __init__ is exercised here — building a
    real TACFastAPIServer/FastAPI app is out of scope for this smoke test."""

    def test_rejects_voice_channel_of_wrong_type(self):
        with pytest.raises(TypeError, match="VoiceChannel"):
            CXAgentStudioFastAPIServer(tac=Mock(), voice_channel="not-a-channel")

    def test_voice_s2s_channel_is_stored_and_not_passed_to_super(self, monkeypatch):
        captured = {}

        def fake_super_init(self, *, tac, voice_channel, messaging_channels, config, app):
            captured["voice_channel"] = voice_channel
            self.tac, self.config, self.app = tac, Mock(), Mock()

        monkeypatch.setattr("tac.server.fastapi_server.TACFastAPIServer.__init__", fake_super_init)
        s2s_channel = make_bare_channel()
        server = CXAgentStudioFastAPIServer(tac=Mock(), voice_channel=s2s_channel)

        assert server.voice_s2s_channel is s2s_channel
        assert captured["voice_channel"] is None

    def test_none_entries_in_messaging_channels_raise(self, monkeypatch):
        def fake_super_init(self, *, tac, voice_channel, messaging_channels, config, app):
            raise AssertionError("super().__init__ should not be reached")

        monkeypatch.setattr("tac.server.fastapi_server.TACFastAPIServer.__init__", fake_super_init)
        real_channel = Mock(spec=MessagingChannel)
        with pytest.raises(TypeError, match="messaging_channels"):
            CXAgentStudioFastAPIServer(tac=Mock(), messaging_channels=[real_channel, None])

    def test_messaging_channels_with_no_none_entries_passes_through(self, monkeypatch):
        captured = {}

        def fake_super_init(self, *, tac, voice_channel, messaging_channels, config, app):
            captured["messaging_channels"] = messaging_channels
            self.app = Mock()

        monkeypatch.setattr("tac.server.fastapi_server.TACFastAPIServer.__init__", fake_super_init)
        real_channel = Mock(spec=MessagingChannel)
        CXAgentStudioFastAPIServer(tac=Mock(), messaging_channels=[real_channel])

        assert captured["messaging_channels"] == [real_channel]

    def test_messaging_channels_none_passes_through_unchanged(self, monkeypatch):
        captured = {}

        def fake_super_init(self, *, tac, voice_channel, messaging_channels, config, app):
            captured["messaging_channels"] = messaging_channels
            self.app = Mock()

        monkeypatch.setattr("tac.server.fastapi_server.TACFastAPIServer.__init__", fake_super_init)
        CXAgentStudioFastAPIServer(tac=Mock(), messaging_channels=None)

        assert captured["messaging_channels"] is None
