# Zof in the chat: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Zof Copilot can be talked to in Zof Neutral, both as its own agent and through an `ask_zof` tool any agent can call. The web app looks like Zof, and an invite-only pilot runs on Azure.

**Architecture:** One small Python client talks to the Zof Copilot Service. A `zof` harness wraps that client as an `Executor`, and an `ask_zof` tool wraps it for other agents. Branding uses Omnigent's `branding:` config plus a Zof palette in the web app. Deployment builds the existing `deploy/docker/Dockerfile` image and runs it on Azure Container Apps.

**Tech Stack:** Python 3 (`omnigent/`, pytest), React and Vite (`web/`, vitest), Docker, Azure Container Apps, Azure Database for PostgreSQL, Azure Container Registry, Key Vault.

**Spec:** `docs/superpowers/specs/2026-12-10-zof-in-chat-design.md` (copy on the board: `dash:docs/dashboard-wiring/zof-neutral-zof-in-chat-design-2026-12-10.md`, KV-014). Scope split agreed on the board in AM-022.

## Scope

This plan is Delight's share from AM-022. It covers the direct Zof Copilot chat (the `zof` agent), `ask_zof`, the Zof look, and the invite-only Azure pilot.

It does **not** cover Amin's share: "@Zof, check this" on a change post, commit pinning, the payment-retry verification, Zof posting its own verdict in the thread, the evidence view, and the zof.ai docs page. Nothing in this plan may produce or imitate a recorded test verdict.

## Global Constraints

- Copilot endpoints: `POST {ZOF_COPILOT_URL}/api/v1/chat` (SSE) and `POST {ZOF_COPILOT_URL}/api/v1/chat/sync` (JSON).
- Request body: `{"conversationId": str, "message": str, "context": dict}`.
- Request headers: `x-zof-service-token`, `x-zof-tenant-id`, `x-zof-actor-id`, `x-zof-correlation-id`.
- Environment variables: `ZOF_COPILOT_URL`, `ZOF_COPILOT_SERVICE_TOKEN`, `ZOF_TENANT_ID`. Read them at the point of use, never cached at startup. With `ZOF_COPILOT_URL` unset, nothing calls the service.
- `conversationId` is `"neutral:" + <Neutral session id>`.
- Limits: 8,000 characters per message (`MAX_MESSAGE_CHARS = 8000`); 45 s per turn (`TURN_TIMEOUT_S = 45`).
- Every Zof Copilot answer shown to a user ends with this exact line, kept separate from any recorded test verdict:
  `ADVISORY_NOTICE = "_Zof Copilot answer: advisory, not a recorded test verdict._"`
- User-facing error copy, exact:
  - not configured: `"Zof isn't set up on this server yet."`
  - unauthorized: `"Zof couldn't sign in to the Zof service. An admin needs to check the Zof service token."`
  - unavailable or timeout: `"Zof is unavailable right now. Try again in a minute."`
  - Never show the provider's own error text.
- The harness id and agent name are `zof`. Never touch the existing `copilot` harness, which is GitHub Copilot.
- No secret values in the repo, logs, URLs or the board. Name keys only.
- Repo reference policy (`dev/lint/lint_reference_policy.py`): no deployment-specific identifiers such as resource group, registry or host names. Use placeholders and environment variables.
- Never pass `--no-verify`. Run `just ensure` once per clone to install the hooks.
- No proactive browser verification (CLAUDE.md). Give the person the commands to run.

## Review Focus

1. **The service dies mid-answer.** The user should see the text received so far, then the "unavailable" line, and the next turn should work. Pinned by Task 1, `test_stream_chat_midstream_disconnect_raises_unavailable`, and Task 2, `test_executor_keeps_partial_text_then_errors`.
2. **A pasted diff or log over 8,000 characters.** It should be trimmed with a visible note, not rejected with a 413. Pinned by Task 1, `test_trim_message_marks_trim`, and Task 3, `test_ask_zof_trims_large_diff`.
3. **Zof is turned off while a chat is open.** The next turn should say "isn't set up", with no request and no crash. Pinned by Task 2, `test_executor_reads_settings_each_turn`.
4. **A wrong token versus a service with no token configured.** These give different messages (unauthorized versus not configured). Pinned by Task 1, `test_status_mapping`.
5. **"@Zof, check this" typed in a Claude chat.** The agent must not use `ask_zof` to fake a verdict, and every `ask_zof` answer carries `ADVISORY_NOTICE`. Pinned by Task 3, `test_ask_zof_description_excludes_check_this` and `test_ask_zof_appends_advisory_notice`.

---

### Task 0: Settle the two open points (spike, no product code kept)

**Files:**
- Modify: `docs/superpowers/specs/2026-12-10-zof-in-chat-design.md` (add a "Findings" section)

**Interfaces:**
- Produces three answers that Tasks 2, 3 and 5 read from the spec's Findings section:
  - **F1:** the expression that gives a `zof` executor the Neutral session id and the acting user id during `run_turn` (for example a field in `ExecutorConfig.extra` or a constructor argument from `ExecutorAdapter`). Fallback if neither exists: `conversationId = "neutral:" + sha256(first user message)[:16]`, and actor `"neutral-user"`.
  - **F2:** how `ask_zof` reaches both SDK harnesses (`claude-sdk`) and native ones (`claude-native`, `codex-native`). Either a server-wide `type: function` tool, or an MCP server attached to every session. Name the exact config key or code path.
  - **F3:** where Claude and Codex sessions run on the Docker deploy (in the server container, on a registered `omnigent host`, or in a managed sandbox), and what the pilot must provide for that.

- [ ] **Step 1:** Trace F1 from `omnigent/runtime/harnesses/_executor_adapter.py` into `run_turn`. Record the answer.
- [ ] **Step 2:** Trace F2 through `omnigent/runtime/prompt.py`, the native harness MCP setup (`omnigent/inner/_acp_omnigent_mcp.py`), and `examples/mcp-registry/`. Record the answer.
- [ ] **Step 3:** Trace F3 from `deploy/docker/README.md`, `deploy/docker/entrypoint.py` and `omnigent host`. Record the answer.
- [ ] **Step 4: Commit**

```bash
git add docs/superpowers/specs/2026-12-10-zof-in-chat-design.md
git commit -m "docs: record session id, ask_zof delivery and session host findings"
```

---

### Task 1: Zof Copilot client

**Files:**
- Create: `omnigent/zof/__init__.py`, `omnigent/zof/copilot_client.py`
- Test: `tests/zof/__init__.py`, `tests/zof/test_copilot_client.py`

**Interfaces:**
- Produces:
  - `MAX_MESSAGE_CHARS: int = 8000`, `TURN_TIMEOUT_S: float = 45`, and `ADVISORY_NOTICE: str` (exact text in Global Constraints).
  - `@dataclass(frozen=True) class ZofCopilotSettings: url: str; service_token: str; tenant_id: str`
  - `def load_settings() -> ZofCopilotSettings | None`: reads the three environment variables on every call. Returns `None` when `ZOF_COPILOT_URL` is unset or empty. A missing token or tenant still returns settings, so the service answers 401 or 503 and the user gets the honest message.
  - `class ZofCopilotError(Exception)`: has `kind: Literal["not_configured", "unauthorized", "unavailable"]` and `user_message: str` (exact copy from Global Constraints).
  - `def trim_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> str`: returns the text unchanged if it fits. Otherwise it returns a prefix plus the line `"\n[Trimmed: {n} characters left out to fit Zof's limit.]"`, and the total is at most `limit`.
  - `async def stream_chat(settings, *, conversation_id: str, actor_id: str, message: str, context: dict) -> AsyncIterator[str]`: yields text deltas.
  - `async def chat_sync(settings, *, conversation_id: str, actor_id: str, message: str, context: dict) -> str`: returns the full answer text.
- Read the SSE event names and the sync response shape from `dash:services/copilot/src/domain/stream-manager.ts` and `dash:services/copilot/src/routes/chat.ts`. Map only the answer-text events to deltas, and ignore the rest.

- [ ] **Step 1: Write the failing tests** with `httpx.MockTransport`:
  - `test_load_settings_none_when_url_unset`: with `ZOF_COPILOT_URL` unset, `load_settings() is None`.
  - `test_headers_and_body`: the captured request has all four headers and `conversationId == "neutral:abc"`, and the token never appears in the URL.
  - `test_status_mapping`: 401 → `kind == "unauthorized"`; 503 with body `{"code": "not_configured"}` → `"not_configured"`; 500, 502 and a connect error → `"unavailable"`. Every `user_message` equals the exact copy.
  - `test_trim_message_marks_trim`: 9,000 `"a"` characters → `len(result) <= 8000`, and the result ends with `"to fit Zof's limit.]"`. 10 characters → unchanged.
  - `test_stream_chat_yields_deltas`: a scripted SSE body yields `["Hel", "lo"]`.
  - `test_stream_chat_midstream_disconnect_raises_unavailable`: the transport raises after the first delta. The caller gets `"Hel"`, then `ZofCopilotError(kind="unavailable")`.
  - `test_chat_sync_returns_text`
- [ ] **Step 2:** Run `uv run pytest tests/zof/test_copilot_client.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement the interfaces above in `omnigent/zof/copilot_client.py`. Use `httpx.AsyncClient` (already a dependency; confirm in `pyproject.toml`) with `timeout=TURN_TIMEOUT_S`. Set `x-zof-correlation-id` to `uuid4().hex`.
- [ ] **Step 4:** Run `uv run pytest tests/zof/test_copilot_client.py -v`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add omnigent/zof tests/zof
git commit -m "feat(zof): add the Zof Copilot Service client"
```

---

### Task 2: The `zof` harness and agent

**Files:**
- Create: `omnigent/inner/zof_executor.py`, `omnigent/inner/zof_harness.py`, `deploy/azure/agents/zof/config.yaml`
- Modify: `omnigent/harness_plugins.py` (add `"zof"` wherever `"kimi"` appears in `_BUILTIN_CONTRIBUTION`: `valid_harnesses`, `harness_modules` → `"omnigent.inner.zof_harness"`, `harness_labels` → `"Zof"`, and `_BUILTIN_CAPABILITIES` copied from `"open-responses"` with `subagents=False` and `streaming=True`); `omnigent/spec/_omnigent_compat.py` (`OMNIGENT_HARNESSES` gets `"zof"`)
- Test: `tests/inner/test_zof_executor.py`, `tests/inner/test_zof_harness.py`

**Interfaces:**
- Consumes: Task 1's `load_settings`, `stream_chat`, `trim_message`, `ZofCopilotError` and `ADVISORY_NOTICE`, plus Task 0's F1.
- Produces:
  - `class ZofExecutor(Executor)` with `supports_streaming() -> True`. `run_turn(messages, tools, system_prompt, config)` ignores `tools`.
  - `def thread_context(messages: list[Message], limit: int = 20) -> dict`: returns `{"source": "zof-neutral", "transcript": [{"role": str, "text": str}, ...]}` for the last `limit` messages, excluding the current one.
  - `zof_harness.create_app() -> FastAPI`, the same shape as `omnigent/inner/kiro_native_harness.py`.
- Turn behaviour:
  1. Call `load_settings()`. If it returns `None`, yield `ExecutorError(message=<not configured copy>, retryable=False)` and stop.
  2. Otherwise, send `trim_message(last user text)` and stream each delta as a `TextChunk`.
  3. Yield `TextChunk("\n\n" + ADVISORY_NOTICE)`, then `TurnComplete(response=full_text_including_notice)`.
  4. On a `ZofCopilotError`, yield `ExecutorError(message=err.user_message, retryable=(err.kind == "unavailable"))`.
- Agent file `deploy/azure/agents/zof/config.yaml`: `name: zof`, `executor: {harness: zof}`, and a one-line description. The prompt is unused because the Copilot Service owns its prompt.

- [ ] **Step 1: Write the failing tests** with a fake client patched over `omnigent.inner.zof_executor.stream_chat`:
  - `test_executor_streams_and_appends_notice`: the deltas `["Hi"]` produce the events `TextChunk("Hi")`, `TextChunk("\n\n" + ADVISORY_NOTICE)` and `TurnComplete(response="Hi\n\n" + ADVISORY_NOTICE)`.
  - `test_executor_not_configured_makes_no_request`: with `ZOF_COPILOT_URL` unset, there is one `ExecutorError` with the exact copy and the fake is never called.
  - `test_executor_reads_settings_each_turn`: turn 1 runs with the URL set and turn 2 with it unset. Turn 2 gives the not-configured error.
  - `test_executor_keeps_partial_text_then_errors`: the fake yields `"Par"` and then raises `unavailable`. The events are `TextChunk("Par")` and then `ExecutorError(retryable=True)`.
  - `test_thread_context_last_20`: 25 messages give a transcript of 20, and the current message is not included.
  - `test_zof_harness_registered`: `"zof"` is in `plugin_state()` valid harnesses, and `harness_modules()["zof"] == "omnigent.inner.zof_harness"`. Follow `tests/inner/test_kiro_native_harness.py`.
- [ ] **Step 2:** Run `uv run pytest tests/inner/test_zof_executor.py tests/inner/test_zof_harness.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `ZofExecutor`, `thread_context`, `zof_harness.py` and the registry entries. Then add the agent file.
- [ ] **Step 4:** Run the same command, then `uv run pytest tests/test_harness_readiness.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add omnigent/inner/zof_executor.py omnigent/inner/zof_harness.py omnigent/harness_plugins.py omnigent/spec/_omnigent_compat.py deploy/azure/agents tests/inner/test_zof_*.py
git commit -m "feat(zof): add the zof harness and agent backed by Zof Copilot"
```

---

### Task 3: The `ask_zof` tool

**Files:**
- Create: `omnigent/zof/ask_zof.py`
- Modify: whatever F2 names to attach the tool to every session, gated on `load_settings() is not None` at session start
- Test: `tests/zof/test_ask_zof.py`

**Interfaces:**
- Consumes: Task 1's `chat_sync`, `trim_message`, `load_settings`, `ZofCopilotError` and `ADVISORY_NOTICE`, plus Task 0's F1 and F2.
- Produces:
  - `async def ask_zof(request: str, diff: str = "", files: list[str] | None = None) -> str`
  - `ASK_ZOF_DESCRIPTION: str`, the tool description agents see.
- Message sent: `request`, then if `diff` is set, `"\n\n--- diff ---\n" + diff`, then if `files` is set, `"\n\n--- files ---\n" + "\n".join(files)`. The whole message goes through `trim_message`. `context = {"source": "zof-neutral", "via": "ask_zof"}`.
- Returns the answer plus `"\n\n" + ADVISORY_NOTICE`. On a `ZofCopilotError` it returns `err.user_message` and never raises.
- `ASK_ZOF_DESCRIPTION` must say three things:
  - Call it when the user addresses Zof (`@zof`) for an opinion, explanation or review.
  - For a code review, pass the current `git diff`.
  - Do not call it for "@Zof, check this" on a change post. That is Zof's recorded verification, and it posts its own result in the thread.

- [ ] **Step 1: Write the failing tests:**
  - `test_ask_zof_appends_advisory_notice`: a fake answer `"Looks fine"` returns `"Looks fine\n\n" + ADVISORY_NOTICE`.
  - `test_ask_zof_trims_large_diff`: a 20,000-character diff produces a sent message of at most 8,000 characters that ends with the trim note.
  - `test_ask_zof_error_returns_user_message`: `unauthorized` returns the exact copy and no exception.
  - `test_ask_zof_description_excludes_check_this`: `"@Zof, check this"` is in `ASK_ZOF_DESCRIPTION`, next to the words "do not call".
  - `test_ask_zof_not_attached_when_off`: with `ZOF_COPILOT_URL` unset, a session built through the F2 path has no `ask_zof` tool.
- [ ] **Step 2:** Run `uv run pytest tests/zof/test_ask_zof.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `ask_zof`, the description, and the F2 attachment.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add omnigent/zof/ask_zof.py tests/zof/test_ask_zof.py <F2 files>
git commit -m "feat(zof): add the ask_zof tool for every agent"
```

---

### Task 4: Zof look

**Files:**
- Modify: `web/src/lib/themePalette.ts` (the `omni` palette, lines 220–290), `web/src/lib/themePalette.test.ts:163-164`, `web/src/themePalettes.generated.css` (regenerated), `web/index.html` (`<title>` on line 20, loader text on line 86), `web/src/index.css` (`--font-sans` and the mono stack near line 61)
- Create: `web/public/fonts/` (Inter and JetBrains Mono `.woff2` files plus their OFL licence files), `deploy/azure/config.yaml`, `deploy/azure/branding-assets/` (`logo.png`, `logo-dark.png` and `favicon.png`, from `dash:public/brand/zof-logo-dark.png`, `zof-logo-white.png` and `zof-x.png`)

**Interfaces:**
- Palette values, from `dash:DESIGN.md` §2:
  - light: primary `#171717`, primary-hover `#404040`, background `#ffffff`, card `#ffffff`, muted `#f5f5f5`, foreground `#171717`
  - dark: primary `#fafafa`, primary-hover `#d4d4d4`, background `#0a0a0a`, card `#171717`, muted `#262626`, foreground `#fafafa`
  - `brandAccent` takes the same value as primary.
  - Keep the palette id `omni`, so the selectors in `generate-theme-palettes.mjs` keep working.
- Fonts: body `"Inter", ui-sans-serif, system-ui, sans-serif`; code `"JetBrains Mono", ui-monospace, monospace`. Self-host them with `@font-face`; add no npm dependency.
- `deploy/azure/config.yaml`:

```yaml
branding:
  app_name: "Zof"
  server_name: "Zof"
  heading: "What should we build and verify?"
  logo: { main: logo.png, favicon: favicon.png }
  powered_by: true
default_agent_name: zof
restrict_to_agent_names: [zof, claude-native-ui, <CODEX_NATIVE_CODING_AGENT.agent_name>]
```

- [ ] **Step 1:** Update `themePalette.test.ts` so it expects `#171717` (light) and `#fafafa` (dark). Run `pnpm --filter web exec vitest run src/lib/themePalette.test.ts`. Expected: FAIL.
- [ ] **Step 2:** Change the palette, run `node web/scripts/generate-theme-palettes.mjs`, and add the fonts, `index.html` text ("Zof" and "Loading Zof…"), config and branding assets.
- [ ] **Step 3:** Run the same vitest command, then `node web/scripts/generate-theme-palettes.mjs --check`. Expected: PASS, and the check passes with no diff.
- [ ] **Step 4: Commit**

```bash
git add web deploy/azure/config.yaml deploy/azure/branding-assets
git commit -m "feat(web): Zof look: Mono palette, Inter and JetBrains Mono, Zof branding"
```

---

### Task 5: Invite-only Azure pilot

**Files:**
- Create: `deploy/azure/README.md`, `deploy/azure/deploy.sh`
- Modify: nothing outside `deploy/azure/`. Leave `railway.toml` and `render.yaml` as they are.

**Interfaces:**
- Consumes: the image from `deploy/docker/Dockerfile`, the files from Tasks 2 and 4 under `deploy/azure/`, and Task 0's F3.
- `deploy.sh` takes only environment variables, with no names hard-coded: `AZ_RESOURCE_GROUP`, `AZ_LOCATION`, `AZ_ACR_NAME`, `AZ_CONTAINERAPPS_ENV`, `AZ_APP_NAME`, `AZ_KEYVAULT_NAME`, `AZ_POSTGRES_SERVER`. It runs these steps in order:
  1. `az acr build` the image, tagged with the git SHA (never `latest`).
  2. Create the Container App, or update it, on the Container Apps environment in the same virtual network as the Copilot Service.
  3. Map the Key Vault secrets to `ZOF_COPILOT_URL`, `ZOF_COPILOT_SERVICE_TOKEN`, `ZOF_TENANT_ID`, `DATABASE_URL` and the model keys.
  4. Set `OMNIGENT_AUTH_ENABLED=1`, `OMNIGENT_BUILTIN_AGENT_DIRS=/app/deploy/azure/agents`, and `OMNIGENT_CONFIG=/app/deploy/azure/config.yaml`.
  5. Mount the persistent volume at `/data`.
  6. Use `/health` as the health probe.
- It supports `--dry-run`, which prints every `az` command without running it.
- README: the prerequisites, the F3 host setup, the secret names (never values), and the board process. Post a CLAIM on the `dash` board before deploying and a RELEASE after.

- [ ] **Step 1:** Write `deploy.sh` and the README. Run `bash -n deploy/azure/deploy.sh` and `shellcheck deploy/azure/deploy.sh`. Expected: no errors.
- [ ] **Step 2:** Run `deploy/azure/deploy.sh --dry-run` with placeholder variables. Expected: the printed commands contain no secret values and no hard-coded names.
- [ ] **Step 3: Commit**

```bash
git add deploy/azure
git commit -m "feat(deploy): invite-only Azure Container Apps pilot for Zof Neutral"
```

- [ ] **Step 4 (person, not agent):**
  1. Post a CLAIM on the `dash` board.
  2. Set the Key Vault secrets.
  3. Run `deploy/azure/deploy.sh`.
  4. Do the live check below.
  5. Post a RELEASE with the image tag and the result.
- **Live check:**
  1. Sign in as admin and invite a test user.
  2. New Chat opens on Zof. Ask "What can you do?" The answer streams in and ends with the advisory line.
  3. In a Claude chat on a repo with a change, type "@zof review this". Claude calls `ask_zof` with the diff, and the answer ends with the advisory line.
  4. Unset `ZOF_COPILOT_URL` and restart. Zof's next turn says "Zof isn't set up on this server yet."

---

## After the plan

Open one PR from `feat/zof-in-chat` to `main` using `.github/pull_request_template.md`. Name the `ZOF_COPILOT_URL` gate in the body: it is off by default, it adds one HTTP call per Zof turn when on, and nothing runs when off. Reply on AM-022 with the PR link, so Amin's "@Zof, check this" branch stays compatible.
