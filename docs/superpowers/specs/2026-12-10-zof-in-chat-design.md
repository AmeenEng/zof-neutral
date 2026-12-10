# Zof in the chat: design

Date: 2026-12-10. Branch: `feat/zof-in-chat`.

## Why

Zof Neutral is Omnigent with a new name. Today it's a chat where people work with
Claude, ChatGPT/Codex and other agents. We want Zof inside that chat ("@zof review
this") so the product shows off what Zof does, and we want a web version live under
the Zof brand as fast as possible without cutting corners that we'd have to redo.

## Goals

1. **Zof in the chat.** A user can talk to Zof directly, and can ask any other agent
   in a chat to bring Zof in ("@zof review this").
2. **Looks like Zof.** Name, logo, favicon, colours and fonts match the Zof console.
3. **Web version live.** A public HTTPS URL, invite-only sign-in, running our own image.

## Non-goals (for this pass)

- A true multi-speaker thread where `@zof` skips the main agent and Zof posts as its
  own speaker (option C). Planned as phase 2, below.
- Rewriting Omnigent's UI or removing features we don't use.
- Desktop, iOS and Android apps.
- Per-user Zof accounts (each Neutral user mapped to their own Zof company).

## Anti-goals (a failure even if it works)

- Zof answers that look confident but never saw the code being "reviewed".
- Copilot tokens in the browser, the repo, logs or URLs.
- A fork so far from Omnigent that we can't take its fixes.
- "Omnigent" names or pink accents still showing on the main screens at launch.

## Approaches considered

| | What | Trade-off |
|---|---|---|
| **A. Zof as an agent** | New `zof` harness that sends each turn to the Zof Copilot Service. Zof shows in New Chat and can be a sub-agent. | Smallest and most solid. Zof only sees what's in the chat, not the code. |
| **B. Zof as a tool for every agent** | An `ask_zof` tool every agent can call. In a Claude chat, "@zof review this" makes Claude call Zof with the diff and context. | Works with every agent today, and the calling agent can attach the real diff. The agent decides when to call it and relays the answer. |
| **C. Real `@zof` in the thread** | Server routes `@zof` messages straight to Zof, which posts as its own speaker. | Truest group-chat feel. Needs new server routing and UI, because sessions assume one main agent. |

**Picked: A + B now, C as phase 2.** (Claude's call: the user asked for the fastest
effective plan.) A and B share one Copilot client, so B costs little on top of A. B is
also what makes "review this" real: the calling agent can attach the diff. C is the
polished version, built once A and B prove the Copilot link works.

## Design

### 1. Zof Copilot client (shared)

One small Python module, `omnigent/zof/copilot_client.py`, used by both A and B.

- Calls the Copilot Service (`dash-prod/services/copilot`):
  `POST {ZOF_COPILOT_URL}/api/v1/chat` (SSE stream) for A, `/api/v1/chat/sync`
  (JSON) for B.
- Body: `{ conversationId, message, context }`. The Neutral session ID, prefixed
  `neutral:`, identifies the room. Neutral supplies its authorized history.
- Headers: `x-zof-service-token` (from `ZOF_COPILOT_SERVICE_TOKEN`),
  `x-zof-tenant-id` (from `ZOF_TENANT_ID`, a single Zof company for now),
  `x-zof-actor-id` (the Neutral user id), and `x-zof-correlation-id`.
- Errors map to short, honest messages in the chat ("Zof isn't set up on this
  server yet", "Zof is unavailable, try again"), never the raw provider text. 401
  and 503 `not_configured` are told apart.
- Limits match the Copilot Service: an 8,000-character message cap and a 45 s turn
  timeout. A longer diff is trimmed, and the trim is noted in the message.
- Off by default: with `ZOF_COPILOT_URL` unset, the Zof agent and tool aren't offered
  at all. That's the single gate, and it costs nothing while off.

### 2. A: the `zof` harness and agent

- `omnigent/inner/zof_executor.py`: an `Executor` subclass whose `run_turn` streams
  the Copilot SSE events as `TextChunk`s and ends with `TurnComplete`. It runs no
  local model and no tools. Copy the shape of `MockExecutor` (`omnigent/inner/executor.py`).
- Register the harness as `zof` in `omnigent/harness_plugins.py`. The existing
  `copilot` harness is **GitHub** Copilot and stays untouched.
- Built-in agent `zof` (display name "Zof"), seeded via `OMNIGENT_BUILTIN_AGENT_DIRS`.
  Set `default_agent_name: zof` in the server config so new users start with it.
- Context sent: the user's message plus the last 20 thread messages.

### 3. B: the `ask_zof` tool

- Function tool `ask_zof(request: str, diff: str | None, files: list[str] | None)`,
  using the shared client's sync call.
- Available on the supported chat paths described under F2. The tool description tells agents to call
  it when the user writes `@zof` or asks Zof for something, and to pass the current
  `git diff` when the request is a review.
- The SDK tool and native MCP relay use the same authenticated server route.

### 4. Zof look

- `branding:` block in the pilot config (`deploy/azure/config.yaml`):
  `app_name: "Zof"`, `server_name: "Zof"`, `heading`, logos from dash-prod
  `public/brand/` (`zof-logo-dark.png`, `zof-logo-white.png`, `zof-x.png`), and a
  favicon. SVG isn't accepted, so use PNG.
- Colours: switch the generated palette (`scripts/generate-theme-palettes.mjs` →
  `web/src/themePalettes.generated.css`) to the console's Mono accent: primary
  `#171717` light / `#fafafa` dark, neutral greys, blue only for info.
  Values from dash-prod `DESIGN.md` §2.
- Fonts: Inter (body) and JetBrains Mono (code), as in the console.
- `web/index.html`: title and "Loading…" text say Zof.
- Keep "Powered by Omnigent" (`powered_by: true`). It's honest attribution and fits
  `NOTICE`.
- The pilot picker offers Zof, a pilot-managed Claude Agent SDK connection for advisory reviews, Claude Native for terminal work, and Codex Native.

### 5. Web deploy

- Build our own image from `deploy/docker/Dockerfile` (it builds the web UI from
  source), pushed to Zof's Azure Container Registry, the same registry the console uses.
- Host on **Azure**, where the rest of Zof runs: Azure Container Apps for the server
  and Azure Database for PostgreSQL. Neutral ships no Azure config, so add a
  `deploy/azure/` folder modelled on `deploy/docker/`. Leave `railway.toml` and
  `render.yaml` untouched.
- Auth: built-in accounts, invite-only (`OMNIGENT_AUTH_ENABLED=1`), as in the Docker stack.
- Secrets kept in Azure Key Vault and set by a person, never committed: `ZOF_COPILOT_URL`,
  `ZOF_COPILOT_SERVICE_TOKEN`, `ZOF_TENANT_ID`, model keys.
- Run Neutral in the same Azure network as the Copilot Service, so it calls the
  service privately and the service stays off the public internet.
- The pilot dispatches agent sessions to a registered host. Direct Zof uses
  that host for turn dispatch and the API for its Copilot request.

## Phase 2: true `@zof` in the thread (C)

The server spots a message that starts with `@zof`, sends it with the thread and the
session's diff to the Copilot Service, and posts the answer as a Zof message in the
same thread, without the main agent's turn. Needs a speaker field on messages and a
web render for it. Design separately once phase 1 is live.

## Order of work

1. Check the two open points above (sessions on a deployed server; tool vs MCP).
2. Copilot client + `zof` agent (A), tested against a local Copilot Service.
3. `ask_zof` tool (B).
4. Branding and colours.
5. Image build + Azure deploy, then a live check: sign in, chat with Zof, and
   "@zof review this" in a Claude chat.

## Left to the builder

File names inside `omnigent/zof/`, how the SSE events map to `TextChunk`, how the
trim note is worded, test placement (follow `tests/README.md`), and the image
build pipeline details.

## Needed from people

- The Copilot Service URL and a service token for Neutral, kept in Azure Key Vault by a person.
- The Zof company (tenant) id Neutral should act as.
- An Azure resource group and the deploy permissions for it, following the console's
  release process (claim on the board before any deploy).

## Implementation findings

### F1 — who is speaking and what the room remembers

A fresh browser sign-in enables advisory chat. Neutral records the sender and
the saved input when it forwards the turn to its registered host. The host
calls the server with the room and input IDs. The server verifies the bound
host, active input, account and current edit access before calling Copilot and
before releasing the reply. A second person can queue a question while the
first answer is streaming. People signed in before the update need to sign in
again to use Zof.

Copilot stores history for conversation IDs that its conversation API issues to
a tenant and actor. The chat endpoint reads the latest message and does not
consume a caller-supplied transcript. Neutral keeps the stable room ID on the
wire and quotes recent visible user and assistant turns in the message it sends.
The current question takes priority within the 8,000 UTF-16-unit limit.

### F2 — asking Zof from another agent

The Claude SDK tool and Codex Native MCP relay use
`POST /v1/sessions/{session_id}/mcp`. The relay carries the turn identity
outside the model-supplied arguments. The server checks the editor's access,
applies the tool policies and supplies the service credential. For Codex
Native, the server also compares the delivery ID that was sent with the
independent ID echoed by the native conversation. A tool response includes
the advisory notice. Verification of a posted change has its own endpoint.

The current Claude Native terminal accepts a paste and assigns its own
transcript ID. Two people can type identical text. The terminal therefore
omits the advisory tool until it can tie an input to the signed-in sender.
An invited editor can use the pilot-managed Claude Agent SDK connection on their assigned registered host. Each advisory call uses that editor’s saved input. A second editor can submit their own review under their own identity.

### F3 — pilot execution host

The pilot image runs the API on port 8000. Each invited user needs a compatible
registered host for direct Zof, Claude and Codex chat. The host connects to the
API over the runner tunnel. Native sessions also need their CLI and workspace
on that host. Only the API receives the Copilot credential and reaches its
private endpoint. The deployment and invitation checks are in
[`deploy/azure/README.md`](../../../deploy/azure/README.md).
