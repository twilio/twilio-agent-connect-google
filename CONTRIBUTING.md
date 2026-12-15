# Contributing to `twilio-agent-connect-google`

We'd love for you to contribute to our source code and to make `twilio-agent-connect-google` even better than it is today! Here are the guidelines we'd like you to follow:

- [Code of Conduct](#code-of-conduct)
- [Question or Problem?](#got-an-apiproduct-question-or-problem)
- [Issues and Bugs](#found-an-issue)
- [Feature Requests](#want-a-feature)
- [Documentation Fixes](#want-a-doc-fix)
- [Submission Guidelines](#submission-guidelines)
- [Coding Rules](#coding-rules)
- [Security](#security)

## Code of Conduct

Help us keep this project open and inclusive. Please be kind and considerate of other developers, and treat all community members with respect. See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for the full text.

## Got an API/Product Question or Problem?

If you have questions about how to use this package, please check out the [README](README.md) and the [examples](getting_started/examples/README.md) first. The [deployment guides](deploy/README.md) cover running a TAC server on Google Cloud.

If you still need help, reach out to [Twilio Support](https://www.twilio.com/help/contact). GitHub issues are reserved for bug reports and feature requests, not general support questions.

## Found an Issue?

If you find a bug in the source code or a mistake in the documentation, you can help us by submitting an issue to our [GitHub Repository][github]. Even better, you can submit a Pull Request with a fix.

## Want a Feature?

You can request a new feature by submitting an issue to our [GitHub Repository][github].

If you would like to implement a new feature then consider what kind of change it is:

- **Major Changes** should be discussed first in an issue so that we can coordinate efforts, prevent duplication of work, and help you craft the change so that it is successfully accepted into the project.
- **Small Changes** can be crafted and submitted to the [GitHub Repository][github] as a Pull Request.

## Want a Doc Fix?

If you want to help improve the docs, create an issue or submit a Pull Request with your proposed changes.

## Submission Guidelines

### Submitting an Issue

Before you submit your issue, search the archive — maybe your question was already answered.

If your issue appears to be a bug, and hasn't been reported, open a new issue. Help us maximize the effort we can spend fixing issues and adding new features by not reporting duplicate issues. Providing the following information will increase the chances of your issue being dealt with quickly:

- **Overview of the Issue** - if an error is being thrown, include the stack trace
- **Motivation / Use Case** - explain why this is a bug for you
- **Package Version** - which version of `twilio-agent-connect-google` are you using?
- **Connector** - which connector is affected (Agent Platform, CX Agent Studio, or Conversational Agents)?
- **Python Version** - which version of Python are you running? (must be 3.10 or 3.11)
- **Operating System** - if relevant
- **Reproduce the Error** - provide steps or an isolated code snippet that reproduces the issue
- **Related Issues** - has a similar issue been reported before?
- **Suggest a Fix** - if you can't fix the bug yourself, perhaps you can point to what might be causing the problem

Please don't include Twilio credentials, Google Cloud service account keys, or full project identifiers in issues or code snippets.

### Submitting a Pull Request

Before you submit your Pull Request (PR) consider the following:

1. Search [GitHub](https://github.com/twilio/twilio-agent-connect-google/pulls) for an open or closed PR that relates to your submission. You don't want to duplicate effort.

2. Fork the repo and create a new branch from `main`:

   ```shell
   git checkout -b my-fix-branch main
   ```

3. Set up your development environment:

   ```shell
   make dev-setup
   ```

4. Make your changes, **including appropriate test cases**.

5. Follow our [Coding Rules](#coding-rules).

6. Run the full validation suite and ensure all checks pass:

   ```shell
   make check
   ```

7. Commit your changes with a descriptive commit message.

8. Push your branch to GitHub:

   ```shell
   git push origin my-fix-branch
   ```

9. Open a Pull Request against `main` and fill out the [PR template](.github/PULL_REQUEST_TEMPLATE.md).

After your pull request is merged, you can safely delete your branch and pull the changes from the main (upstream) repository.

## Coding Rules

To ensure consistency throughout the source code, keep these rules in mind as you are working:

- **Tests** - All features or bug fixes must be tested. Write tests using [pytest](https://docs.pytest.org/).
- **Type Safety** - Code must pass `make type-check` (mypy with the project's configured strictness settings).
- **Linting** - Code must pass `make lint` (ruff).
- **Formatting** - Code must pass `make format` (ruff format — line length 100). Run `make format` to auto-fix.
- **Python Version** - Target Python 3.10 and 3.11. Use modern syntax (type unions with `|`, etc.).
- **Validation** - Use [Pydantic](https://docs.pydantic.dev/) for runtime validation and type inference.
- **Optional Dependencies** - Each connector's Google Cloud dependencies live behind its own extra (`vertex-ai`, `cx-agent-studio`, `conversational-agents`). Keep imports of those SDKs inside the connector that needs them so installing one extra doesn't pull in the others.

## SDK Compatibility Checks

`make check` runs against the `twilio-agent-connect` version in `uv.lock`. CI runs the same `make lint`, `make type-check` and `make test` targets against that version, and again, as the `TAC Compat - <version>` jobs, against the latest patch of every SDK minor allowed by the `twilio-agent-connect` range in `pyproject.toml`.

If one of those jobs fails, its job summary shows the commands to reproduce it locally. Then either:

1. Keep supporting that version: avoid or guard the SDK API that is missing or different there.
2. Drop it on purpose: raise the lower bound of every `twilio-agent-connect` requirement in `pyproject.toml` and run `uv lock`. The matrix follows the new range automatically.

## Security

### Secure Coding Practice

Contributions follow the [OWASP Secure Coding Practices Quick Reference Guide](https://owasp.org/www-project-secure-coding-practices-quick-reference-guide/), plus these project rules:

- **Validate inbound Twilio requests** - Inbound routes come from the core SDK's `TACFastAPIServer`, which checks the `X-Twilio-Signature` of every route it registers and of the voice WebSocket handshake against the configured Auth Token: an HTTP request with a missing or invalid signature gets a 403, and a WebSocket is closed with code 1008 before it is accepted. `CXAgentStudioFastAPIServer` (`src/tac_google/connectors/cx_agent_studio/server.py`) registers the speech-to-speech TwiML route and Media Streams WebSocket behind the same checks, with `build_http_signature_dependency` and `build_websocket_signature_dependency` from `tac.server`. Protect any new inbound route the same way. Routes an app adds on `server.app`, such as the chat example's `/token`, are not validated by TAC. The deploy guides run on Cloud Run with `--allow-unauthenticated`, so the signature check is what authenticates Twilio's requests.
- **Keep content and credentials out of logs** - Never log message bodies, transcripts, memory, call audio, agent responses, tool arguments or results, Google access tokens, Twilio credentials or `Authorization` headers, or unmasked phone numbers and emails. Log identifiers such as the conversation ID instead. Log through `get_logger()` from `tac.core.logging` (also exported as `tac.get_logger()`), whose formatters scrub phone and email patterns as a safety net; mask any address you do need with `mask_phone`, `mask_email` or `mask_address` (`tac.utils.redaction`).
- **Credentials come from configuration** - Twilio credentials come only through `TACConfig` or `TACConfig.from_env()`, and Google credentials only from Application Default Credentials (`google.auth.default()`), which on Cloud Run is the service's runtime service account. The deploy guides store the Twilio credentials in Secret Manager (`secret/secrets.sh`) and pass them to Cloud Run with `--set-secrets`. Never put real credentials or service account keys in code, examples, tests or fixtures: use obvious placeholders such as `ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`, `your_auth_token` or `token`, and keep `.env` files out of commits. Secret scanning with push protection is enabled on this repository.
- **Call fixed hosts** - The connectors call only Google Cloud API hosts: `https://ces.googleapis.com` and `wss://ces.googleapis.com` (CX Agent Studio), `https://dialogflow.googleapis.com` or `https://<location>-dialogflow.googleapis.com` (Conversational Agents), and `https://<location>-aiplatform.googleapis.com` and the Vertex AI SDK (Agent Platform), where `<location>` comes from the configured agent resource name. Speech-to-speech also calls the Twilio REST API through the `twilio` SDK to transfer an escalated call, to a Studio URL built from the configured account and `TWILIO_STUDIO_HANDOFF_FLOW_SID`, never from agent output. The Media Streams URL in the speech-to-speech TwiML comes from the configured `voice_public_domain`, not from the request. Never build a host from webhook, message, media stream or agent output.
- **Validate input at the boundary** - Check configured resource names before use, as `ConversationalAgentsConnector` does for `agent_id`, and parse configuration with Pydantic models such as `VoiceS2SConfig`, which rejects unknown fields. Read Google API responses defensively, with `.get()` and type checks rather than direct indexing, as the `_parse_response` helpers do. A location that becomes part of a Google API host must be a lowercase DNS label (`require_dns_label` in `src/tac_google/connectors/_validation.py`). Agent Engine session IDs pass through `_sanitize_session_id`, Dialogflow session IDs are a `uuid5` of the conversation ID, and CX Agent Studio URL-encodes the conversation ID in its session path; in new code, URL-encode (`urllib.parse.quote(value, safe="")`) or validate an ID before putting it in a URL path.
- **Locked and pinned dependencies** - Dependencies are locked in `uv.lock`, and CI installs with `uv sync --frozen`, so commit the lock file with any dependency change. Dependabot opens weekly update PRs for uv, pip (`.github/ci-requirements.txt` and the ADK deploy agent's `requirements.txt`) and GitHub Actions, and Dependabot security updates are enabled. GitHub Actions are pinned to full commit SHAs with the version in a comment; pin new ones the same way.
- **Reviewed changes only** - `main` takes changes only through pull requests, with a code owner's approval. New pushes dismiss earlier approvals, and the latest push must be approved by someone other than its author. The `All Checks Passed` status check is required. Force pushes to and deletion of `main` are blocked.

### Security Tests

These tests run in CI with the rest of `make test`:

- **Signature validation** - `tests/connectors/test_cx_agent_studio_server.py` - `TestSignatureValidation` (on a real `CXAgentStudioFastAPIServer` app, the speech-to-speech TwiML route returns 403 without a valid `X-Twilio-Signature`, and the Media Streams WebSocket closes with code 1008).
- **Session IDs in URL paths**
  - `tests/connectors/agent_platform/test_base.py` - `TestSanitizeSessionId` (a conversation ID is reduced to lowercase letters, digits and hyphens before it becomes an Agent Engine session ID).
  - `tests/connectors/test_cx_agent_studio_connector.py` - `TestSessionName` (the conversation ID is URL-encoded in the CES session path).
- **Outbound hosts**
  - `tests/connectors/agent_platform/test_base.py` - `TestAgentEngineBaseUrl` (the Agent Engine host comes from the deployed agent's resource name, an agent without one is rejected, and so is a location that isn't a DNS label).
  - `tests/connectors/test_conversational_agents_connector.py` - `TestAgentIdValidation` (a malformed `agent_id`, or one whose location isn't a DNS label, is rejected before any host is built).
  - `tests/connectors/test_cx_agent_studio_voice_s2s.py` - `TestHandleIncomingCall` (the Media Streams URL comes from the host-supplied URL or the configured `voice_public_domain`, and a call with neither raises).
- **Sender allow-lists** - `tests/connectors/test_channels.py` - `TestRcsAndWhatsappGatedOnResource` and `TestMultipleSenders` (RCS and WhatsApp channels are built only when their sender IDs or numbers are configured).
- **Dialed-number allow-list**
  - `tests/connectors/test_cx_agent_studio_voice_s2s.py` - `TestDialedNumberAllowList` (speech-to-speech needs configured phone numbers, answers a call to any other number with `<Reject/>` and reports it with `dropped_inbound`, and doesn't check SIP or Twilio Client calls).
  - `tests/connectors/test_cx_agent_studio_server.py` - `TestDialedNumber` (the server passes the signed webhook's `To` to that check).
- **Log hygiene** - `tests/connectors/test_log_hygiene.py` (failed agent calls log the method, path and status code but no response body or user text; the `end_session` reason, the Media Streams `start` event and webhook payloads aren't logged; a failed `on_conversation_ended` callback logs only its error type; and a rejected call's dialed number is masked).

New security-relevant behaviour comes with a test listed here.

[github]: https://github.com/twilio/twilio-agent-connect-google
