# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Keep it accurate: when a change alters anything described here (behavior, commands, layout, CI), update this file in the same PR.

If a PR, including later pushes to it, conflicts with anything in this file, the PR must also update this file to match before it merges.

## Project Overview

twilio-agent-connect-google is an open-source library providing Google Cloud integrations for Twilio Agent Connect (TAC). It contains connectors that combine a Google Cloud agent runtime integration with multi-channel conversation management.

**Key Architecture**: twilio-agent-connect-google is a separate package that depends on TAC (core Python) as an external dependency. It does NOT contain TAC source code — it imports from the `tac` package.

## Understanding TAC

TAC (Twilio Agent Connect) is middleware that integrates with Twilio platform services:
- **Conversation Orchestrator** - Organizes voice/SMS/WhatsApp into conversations
- **Conversation Memory** - Stores customer context, preferences, and history
- **Conversation Intelligence** - Extracts insights via language operators
- **Knowledge** - Semantic search over knowledge bases

**In twilio-agent-connect-google**: Connectors register `on_message_ready()` and `on_conversation_ended()` callbacks on a `TAC` instance, inject Conversation Memory into the message sent to the Google agent, and route each reply back on the channel it arrived on. The TAC conversation id is the key for per-conversation agent state (an ADK or Dialogflow session, a CES session).

## Development Commands

```bash
make sync              # Install dependencies (uv sync --all-extras --all-packages)
make dev-setup         # Full dev setup (sync + pre-commit hooks)
make format            # Format with ruff
make lint              # Lint check only
make type-check        # mypy (disallow_untyped_defs)
make test              # Run pytest
make check             # All checks (lint + type-check + test)
make docs              # Build the docs site into site/ (--strict, fails on broken links)
make docs-serve        # Serve docs locally with live reload
make docs-versions     # List versioned docs published to gh-pages
```

Lint and format run ruff over the whole repo; mypy covers `src/tac_google` and `getting_started`; pytest covers `tests/`.

## Package Structure

```
src/tac_google/
├── __init__.py                          # Only exposes __version__ (see Import Patterns)
├── _version.py
└── connectors/
    ├── __init__.py                      # Public exports for every connector
    ├── _channels.py                     # ConnectorChannels (SMS/Chat always, RCS/WhatsApp when configured)
    ├── _injected_memory.py              # Voice-only record of memory already injected
    ├── agent_platform/                  # Agents on GCP Agent Platform Runtime (Agent Engine)
    │   ├── _base.py                     # AgentEngineConnectorBase (channel wiring, session creation, errors)
    │   ├── adk_connector.py             # ADKAgentEngineConnector
    │   └── studio_connector.py          # StudioAgentEngineConnector
    ├── cx_agent_studio/                 # Agents built in CX Agent Studio (Customer Engagement Suite)
    │   ├── connector.py                 # CXAgentStudioConnector
    │   ├── server.py                    # CXAgentStudioFastAPIServer (S2S voice routes, health checks, SIGTERM drain)
    │   └── voice_s2s/
    │       ├── channel.py               # VoiceS2SChannel (native speech-to-speech over BidiRunSession)
    │       └── config.py                # VoiceS2SConfig
    └── conversational_agents_connector.py   # ConversationalAgentsConnector (Dialogflow CX)

tests/connectors/                        # pytest suite, one module per connector plus test_channels.py
getting_started/examples/                # Runnable FastAPI examples per connector, plus features/
deploy/                                  # Cloud Run deployment guides (agent_platform, cx_agent_studio, conversational_agents)
docs/                                    # MkDocs sources for the published API reference
```

## Code Conventions

- **Python 3.10 and 3.11**: `requires-python` is `>=3.10,<3.12`. Use modern syntax (`str | None`, `list[str]`) with `from __future__ import annotations`.
- **mypy**: `disallow_untyped_defs` and `disallow_incomplete_defs` are on, so every function needs full type hints. Guard Google SDK type-only imports with `TYPE_CHECKING`.
- **ruff**: Line length 100, rule sets `E W F I B C4 UP N`, isort ordering with `tac_google` as first-party.
- **Imports from TAC**: Always import from the `tac` package; never copy or re-export TAC classes from `tac_google`.

## Dependencies

### Core Dependency

```toml
dependencies = [
    "twilio-agent-connect>=2.7.0,<3",
]
```

### Optional Extras

- `server` - FastAPI server (`twilio-agent-connect[server]`) and `python-dotenv`
- `vertex-ai` - Agent Platform connectors (`google-cloud-aiplatform[reasoningengine,agent-engines]`, `google-genai`, `google-auth`)
- `cx-agent-studio` - CX Agent Studio connector (`google-auth`, `requests`, `websockets`)
- `conversational-agents` - Dialogflow CX connector (`google-auth`, `requests`)
- `dev` - All SDKs plus pytest, ruff, mypy and type stubs
- `docs` is a dependency group (`uv run --group docs ...`), not an extra

## Key Concepts

### Connectors

Connectors combine agent runtime integration with channel management. Each one:
- Builds the channel set: SMS and Chat always; RCS and WhatsApp only when `TWILIO_RCS_SENDER_ID` / `TWILIO_WHATSAPP_NUMBER` is configured. Their `*_config` args are tuning only and never enable a channel. Gating reads the singular `rcs_sender_id` / `whatsapp_number`, which TAC 2.6.0+ back-fills from the plural allowlists (`TWILIO_PHONE_NUMBERS`, `TWILIO_RCS_SENDER_IDS`, `TWILIO_WHATSAPP_NUMBERS`), so multiple numbers need no code here; `tests/connectors/test_channels.py` covers it.
- Exposes channels as attributes (`voice`, `sms`, `chat`, and `rcs` / `whatsapp`, which are `None` when not configured). Filter out `None` before handing channels to a server.
- Registers with TAC via `on_message_ready()` and `on_conversation_ended()`.
- Calls `tac.register_partner_connector(PartnerConnector.GOOGLE_*, __version__)` in `__init__`, so every outbound Twilio request carries a `tac-google/<version> (<ConnectorName>)` User-Agent token. A new connector needs its own `PartnerConnector` entry, which ships in a `twilio-agent-connect` release.
- Injects Conversation Memory into the message sent to the agent.

**ConnectorChannels** (`connectors/_channels.py`): shared builder for SMS, Chat, RCS and WhatsApp. Voice is built by each connector itself because `CXAgentStudioConnector` has to choose between two voice channel types.

**ADKAgentEngineConnector**: ADK agent on Agent Platform Runtime. Creates one session per conversation over REST (for a clean "already exists" signal) and calls `async_stream_query()` per message. Memory is wrapped in `<MEMORY>` ahead of the user text, which is wrapped in `<USER_MESSAGE>`, because the API has a single content channel. The session replays full history, so on voice memory is injected only when it changes between turns, while messaging tags it every turn (`_maybe_tag_message` in `_base.py`, backed by `_injected_memory.py`).

**StudioAgentEngineConnector**: Agent Studio app on Agent Platform Runtime. Same session handling as the ADK connector, but invokes the `:streamQuery` REST endpoint directly since Studio apps have no SDK-bound query methods. Memory is injected the same way.

**CXAgentStudioConnector**: CX Agent Studio (CES) agents over the text `runSession` REST API. The TAC conversation id doubles as the CES session id, so CES keeps history and no local history is built. Memory is prepended every messaging turn, and on voice only when it changes (`_maybe_tag_memory`), because CES replays full history. `voice_config` type picks the voice channel: a `VoiceChannelConfig` builds `voice_cascaded` (ConversationRelay), a `VoiceS2SConfig` builds `voice_s2s`, and `voice` is whichever was built. CES's `end_session` tool is handled in `_handle_end_session`.

**ConversationalAgentsConnector**: Dialogflow CX agents (Playbook or Flow) over the `detectIntent` v3 REST API. Derives one stable session id per conversation (a UUID hash of the TAC conversation id, to fit Dialogflow's 36-character limit). Memory is tagged like the CES connector.

**VoiceS2SChannel**: Native speech-to-speech voice for CES. Bridges Twilio Media Streams audio to CES `BidiRunSession`, with CES doing its own STT/TTS. There are no discrete turns, so `process_webhook` is a no-op and `send_response` raises `NotImplementedError`, and it supports neither Conversation Orchestrator nor Conversation Memory for voice. It requires `TWILIO_PHONE_NUMBER(S)`, and `handle_incoming_call` answers a call whose dialed phone number (`To`) isn't one of them with `<Reject/>` and reports it through `TAC.on_error` with `dropped_inbound`; SIP and Twilio Client calls aren't checked. `CXAgentStudioFastAPIServer` passes it the parsed TwiML webhook. When `endSession.metadata.session_escalated` is true, it plays the rest of the agent's audio, then transfers the call with `calls(callSid).update(url=...)` to TAC's Studio voice handoff URL for `TWILIO_STUDIO_HANDOFF_FLOW_SID`, before the stream closes (closing first hangs up, since nothing follows `<Connect>`). Phone numbers the agent supplies are ignored. With no flow configured, or if the transfer fails (its REST request times out after 10 s), the call hangs up and `TAC.on_error` is told.

### Server

**CXAgentStudioFastAPIServer**: `TACFastAPIServer` plus the TwiML and WebSocket routes for S2S voice. Pass it a `VoiceChannel`, a `VoiceS2SChannel`, or `None`. Every other connector uses `tac.server.TACFastAPIServer` directly.

It also adds `/health/live` (always 200) and `/health/ready` (503 while draining), named without a trailing `z` because Cloud Run reserves some such paths (it answers `/healthz` itself), and its `start()` drains on SIGTERM: an ASGI middleware (`_WebSocketGate`) refuses new WebSockets on every route, HTTP keeps serving, and the server waits up to `drain_timeout` (default 8 s) for open WebSockets before uvicorn shuts down. Calls still open then are closed, and their end-of-call cleanup gets the rest of Cloud Run's fixed 10 s between SIGTERM and SIGKILL (about 2 s). uvicorn's `timeout_graceful_shutdown` is left unset on purpose: capping it would only cut that cleanup short. Stock uvicorn closes every WebSocket with code 1012 within about 0.1 s of SIGTERM, which is why `start()` runs its own `uvicorn.Server` subclass. SIGINT or a second SIGTERM shuts down at once.

### Running multiple instances

Voice is pinned to one instance per call (its WebSocket), so per-call state can stay in process. Messaging turns can land on any instance, so a connector must not rely on in-process state between turns. Every Cloud Run deploy under `deploy/` scales between `MIN_INSTANCES` (default 1) and `MAX_INSTANCES` (default 10), set in its `.env`.

The one piece of cross-turn state is which memory text was already injected on voice (the agent replays history, so injecting it again duplicates it). `_injected_memory.py` keeps it in a local `tac.utils.expiring_dict.ExpiringDict` (24 h TTL, 10,000 entries), which is safe because voice is pinned to one instance. Messaging never touches it: memory is tagged every turn, as in the AWS and Microsoft connectors. The tradeoff is that unchanged memory accumulates in the replayed session history, which is accepted, as in those connectors. Messaging channels should use `memory_mode="always"`, since `"once"` is deprecated there and runs as `"always"` anyway.

## Import Patterns

### Correct Imports

```python
# TAC imports - external dependency
from tac import TAC, TACConfig
from tac.server import TACFastAPIServer

# twilio-agent-connect-google imports - local package
from tac_google.connectors import (
    ADKAgentEngineConnector,
    ConversationalAgentsConnector,
    CXAgentStudioConnector,
    StudioAgentEngineConnector,
)
from tac_google.connectors.cx_agent_studio.server import CXAgentStudioFastAPIServer
```

### Incorrect Imports (DO NOT DO)

```python
# ❌ Wrong - the top-level package only exposes __version__
from tac_google import ADKAgentEngineConnector

# ❌ Wrong - TAC classes live in tac, not tac_google
from tac_google.core import TAC
```

## Example Usage Patterns

### ADK on Agent Platform Runtime

```python
import vertexai
from tac import TAC, TACConfig
from tac.server import TACFastAPIServer
from tac_google.connectors import ADKAgentEngineConnector

client = vertexai.Client(project="my-project", location="us-central1")
tac = TAC(config=TACConfig.from_env())

agent = client.agent_engines.get(
    name="projects/my-project/locations/us-central1/reasoningEngines/123456"
)
connector = ADKAgentEngineConnector(tac=tac, agent=agent)

server = TACFastAPIServer(
    tac=tac,
    voice_channel=connector.voice,
    messaging_channels=[connector.sms],
)
server.start()
```

**See full examples**: `getting_started/examples/agent_platform/`

### CX Agent Studio with Native Voice

```python
from tac_google.connectors import CXAgentStudioConnector, VoiceS2SConfig
from tac_google.connectors.cx_agent_studio.server import CXAgentStudioFastAPIServer

connector = CXAgentStudioConnector(
    tac=tac,
    agent_id="projects/my-project/locations/us/apps/my-app-id",
    voice_config=VoiceS2SConfig(),
)
server = CXAgentStudioFastAPIServer(
    tac=tac,
    voice_channel=connector.voice,
    messaging_channels=[connector.sms, connector.chat],
)
```

**See full examples**: `getting_started/examples/cx_agent_studio/` (`cascaded.py`, `s2s.py`) and `getting_started/examples/conversational_agents.py`

## Testing

Tests live in `tests/connectors/` and use pytest with `@pytest.mark.asyncio` for async tests (see `pytest.ini`). Run with `make test` or `uv run pytest`. Tests should:
- Import from `tac_google` (local) and `tac` (external dependency)
- Mock Google clients and `AuthorizedSession` with pytest fixtures rather than calling Google APIs
- Build a `TAC` stand-in with a `config` attribute when a channel reads `tac.config`; newer TAC releases read more of it

CI's `TAC Compat` matrix also runs lint, mypy and tests against the latest patch of each `twilio-agent-connect` minor in the `pyproject.toml` range (`.github/scripts/tac_versions.py`), so code must work on the oldest supported minor, not just the locked one. Each version runs on the oldest Python that both this package and that release support (for example 3.11 for a release that requires it); a release no supported Python can install is skipped. Reproduce and fix steps: CONTRIBUTING.md, "SDK Compatibility Checks".

## Updating TAC Dependency

New `twilio-agent-connect` releases need no change here. The `pyproject.toml` range already allows them, Dependabot refreshes `uv.lock` weekly, and the `TAC Compat` matrix picks up new minors automatically.

Change the range only when code needs a newer TAC feature. Update every `twilio-agent-connect` constraint in `pyproject.toml` together (the base dependency and each extra that pulls it in), then run `uv lock` and `make check`. Raising the lower bound drops older minors from the `TAC Compat` matrix.

## Documentation

- The public API reference is published at https://twilio.github.io/twilio-agent-connect-google/, versioned with `mike` and deployed from `.github/workflows/docs.yml` on each GitHub release.
- API docs are generated from docstrings by MkDocs Material + mkdocstrings, so **docstrings are published documentation**. Write them for both source readers and the rendered site.
- Use **Markdown** in docstrings: `**bold**`, `- ` bullet lists, backticks for identifiers, and fenced code blocks for examples, with a blank line before a list or fenced block.
- TAC core types (`TAC`, `ConversationSession`, ...) resolve to the TAC Python docs via the `inventories` entry in `mkdocs.yml`, so annotating with real TAC types produces cross-repo links.
- `docs/api/*.md` targets individual modules, not the top-level package. When you add a module, add it to the matching docs page.
- `docs/index.md` and `docs/deploy/**` are one-line snippet includes of `README.md` and the `deploy/` guides. Edit the source Markdown, never the stub, and use absolute GitHub URLs for repo-only paths in those files.
- Verify docs changes with `make docs` (`uv run --group docs mkdocs build --strict`).

## Common Pitfalls

1. **Don't import connectors from `tac_google`** - use `tac_google.connectors`.
2. **Don't copy TAC source code** - TAC is a dependency, not vendored.
3. **Don't pass `None` channels to a server** - `connector.rcs` and `connector.whatsapp` are `None` when not configured.
4. **Connectors own the channels** - don't create separate channel instances for them.
5. **Optional dependencies are gated** - each connector needs its own extra installed.
6. **Python 3.12 is not supported** - `requires-python` is `<3.12`.

## Related Documentation

- TAC Core: [twilio-agent-connect-python](https://github.com/twilio/twilio-agent-connect-python)
- TAC AWS sibling: [twilio-agent-connect-aws](https://github.com/twilio/twilio-agent-connect-aws)
- TAC Microsoft sibling: [twilio-agent-connect-microsoft](https://github.com/twilio/twilio-agent-connect-microsoft)
- Google ADK: [google.github.io/adk-docs](https://google.github.io/adk-docs/)
- Dialogflow CX: [cloud.google.com/dialogflow/cx/docs](https://cloud.google.com/dialogflow/cx/docs)
- Examples: `getting_started/examples/`
- Deployment: `deploy/README.md`
- Published API reference: [twilio.github.io/twilio-agent-connect-google](https://twilio.github.io/twilio-agent-connect-google/)
