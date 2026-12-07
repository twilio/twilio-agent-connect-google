"""Logs must not carry request or response bodies, user text or tool arguments."""

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import requests
from google.genai.errors import APIError
from tac.models.voice import TwiMLRequest

from tac_google.connectors._errors import describe_error
from tac_google.connectors.agent_platform.adk_connector import ADKAgentEngineConnector
from tac_google.connectors.conversational_agents_connector import ConversationalAgentsConnector
from tac_google.connectors.cx_agent_studio.connector import CXAgentStudioConnector
from tests.connectors.test_cx_agent_studio_voice_s2s import (
    FakeCesWebSocket,
    FakeTwilioWebSocket,
    make_bare_channel,
)

SECRET = "end-user-secret-text"


@pytest.fixture
def records() -> Iterator[list[logging.LogRecord]]:
    captured: list[logging.LogRecord] = []

    class ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    logger = logging.getLogger("tac")
    handler = ListHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield captured
    logger.removeHandler(handler)
    logger.setLevel(previous_level)


def _logged(records: list[logging.LogRecord]) -> str:
    formatter = logging.Formatter()
    return "\n".join(
        f"{r.getMessage()} {r.__dict__} {formatter.formatException(r.exc_info) if r.exc_info else ''}"
        for r in records
    )


def _http_error() -> requests.HTTPError:
    request = requests.Request(
        "POST", f"https://ces.googleapis.com/v1/apps/a/sessions/s1:runSession?q={SECRET}"
    ).prepare()
    response = requests.Response()
    response.status_code = 400
    response.request = request
    response._content = f'{{"error": {{"message": "{SECRET}"}}}}'.encode()
    return requests.HTTPError(f"400 Client Error: {response.text}", response=response)


def _genai_error() -> APIError:
    return APIError(400, {"error": {"code": 400, "message": SECRET, "status": "INVALID_ARGUMENT"}})


class TestDescribeError:
    def test_http_error_gives_method_path_and_status_only(self):
        assert describe_error(_http_error()) == "POST /v1/apps/a/sessions/s1:runSession: status 400"

    def test_genai_error_gives_status_only(self):
        assert describe_error(_genai_error()) == "APIError: status 400"

    def test_other_errors_fall_back_to_core(self):
        assert describe_error(ValueError("bad")) == "ValueError: bad"


def _adk_connector(error: Exception) -> ADKAgentEngineConnector:
    connector = ADKAgentEngineConnector.__new__(ADKAgentEngineConnector)
    connector.adk_sessions_created = {"conv-1"}
    connector._last_injected_memory = {}

    async def failing_stream(**_: object):
        raise error
        yield

    connector.agent = Mock(async_stream_query=failing_stream)
    return connector


def _cx_connector(error: Exception) -> CXAgentStudioConnector:
    connector = CXAgentStudioConnector.__new__(CXAgentStudioConnector)
    connector.agent_id = "projects/p/locations/us/apps/a"
    connector._last_injected_memory = {}
    connector._run_session = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    return connector


def _conversational_connector(error: Exception) -> ConversationalAgentsConnector:
    connector = ConversationalAgentsConnector.__new__(ConversationalAgentsConnector)
    connector.agent_id = "projects/p/locations/us-central1/agents/a"
    connector._last_injected_memory = {}
    connector._detect_intent = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    return connector


class TestFailedAgentCall:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "make_connector", [_adk_connector, _cx_connector, _conversational_connector]
    )
    @pytest.mark.parametrize("make_error", [_http_error, _genai_error])
    async def test_logs_status_without_body_or_message(self, records, make_connector, make_error):
        connector = make_connector(make_error())
        context = SimpleNamespace(conversation_id="conv-1", profile_id=None, channel="SMS")

        await connector._handle_message(SECRET, context, None)

        logged = _logged(records)
        assert "status 400" in logged
        assert SECRET not in logged


class TestCXEndSession:
    def test_end_session_reason_is_not_logged(self, records):
        connector = CXAgentStudioConnector.__new__(CXAgentStudioConnector)
        context = SimpleNamespace(conversation_id="conv-1", pending_handoff_data=None)
        data = {"outputs": [{"endSession": {"metadata": {"reason": SECRET}}}]}

        connector._handle_end_session(data, context)

        assert context.pending_handoff_data is not None
        assert SECRET not in _logged(records)


class TestVoiceS2S:
    @pytest.mark.asyncio
    async def test_start_without_call_sid_does_not_log_the_event(self, records):
        channel = make_bare_channel()
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"streamSid": "MZ1", "customParameters": {"n": SECRET}}}]
        )

        await channel.handle_websocket(twilio_ws)

        assert "missing callSid" in _logged(records)
        assert SECRET not in _logged(records)

    @pytest.mark.asyncio
    async def test_process_webhook_does_not_log_the_payload(self, records):
        channel = make_bare_channel()

        await channel.process_webhook({"message": SECRET})

        assert SECRET not in _logged(records)

    @pytest.mark.asyncio
    async def test_failed_conversation_ended_callback_logs_error_type_only(self, records):
        channel = make_bare_channel()
        channel.tac.trigger_conversation_ended = AsyncMock(side_effect=RuntimeError(SECRET))
        channel._start_conversation("CA1")

        await channel._end_conversation("CA1")

        logged = _logged(records)
        assert "Error in conversation ended callback" in logged
        assert "RuntimeError" in logged
        assert SECRET not in logged

    @pytest.mark.asyncio
    async def test_rejected_call_logs_masked_dialed_number(self, records):
        channel = make_bare_channel()
        channel.tac.config.phone_numbers = ["+15555550100"]
        channel.tac.trigger_error = AsyncMock()

        await channel.handle_incoming_call(
            twiml_request=TwiMLRequest(To="+15555550199", CallSid="CA1")
        )

        logged = _logged(records)
        assert "Rejected inbound call" in logged
        assert "+15555550199" not in logged

    @pytest.mark.asyncio
    async def test_failed_task_logs_status_without_body_or_message(self, records):
        channel = make_bare_channel()
        channel._get_access_token = AsyncMock(side_effect=_http_error())  # type: ignore[method-assign]
        twilio_ws = FakeTwilioWebSocket(
            [{"event": "start", "start": {"callSid": "CA1", "streamSid": "MZ1"}}]
        )

        with patch("websockets.connect", AsyncMock(return_value=FakeCesWebSocket([]))):
            await channel.handle_websocket(twilio_ws)

        logged = _logged(records)
        assert "VoiceS2SChannel task failed" in logged
        assert "status 400" in logged
        assert SECRET not in logged
