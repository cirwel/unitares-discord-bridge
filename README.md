# UNITARES Discord Bridge

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![discord.py 2.4+](https://img.shields.io/badge/discord.py-2.4%2B-5865F2.svg)](https://github.com/Rapptz/discord.py)

Discord bot that surfaces UNITARES governance events and Lumen state in Discord.

## What It Does

For a manageable operator view, start with [Reading the existing alert
channels](docs/alert-attention.md): #alerts is the urgent triage entry point;
resident channels carry supporting detail, and acknowledgements are not fixes.

- **Governance events** — Check-ins, verdicts, dialectic sessions
- **Lumen state** — Sensor readings, creature status from the embodied agent
- **Lumen self-iteration** — Provenance-labeled proposal/review/canary attention with critical recovery routing
- **HUD updates** — Live status channels
- **Slash commands** — Status, health, sessions, resume, and Lumen snapshots

## Prerequisites

1. A running UNITARES governance MCP server
2. A running Anima/Lumen MCP server (optional, for sensor/creature data)
3. A Discord bot token and guild ID

## Installation

```bash
git clone https://github.com/CIRWEL/unitares-discord-bridge.git
cd unitares-discord-bridge
pip install -e ".[dev]"
```

## Configuration

Copy `.env.example` to `.env` and set:

| Variable | Description |
|----------|-------------|
| `DISCORD_BOT_TOKEN` | Discord bot token |
| `DISCORD_GUILD_ID` | Discord server (guild) ID |
| `GOVERNANCE_MCP_URL` | Governance MCP server URL (default: `http://localhost:8767`) |
| `ANIMA_MCP_URL` | Anima/Lumen MCP URL (optional) |

Optional: `GOVERNANCE_API_TOKEN`, `ANIMA_API_TOKEN` for authenticated MCP calls.

Self-iteration attention is enabled by default. The bridge polls Anima's
read-only `self_iteration(action="attention")` projection every 60 seconds,
posts each stable record once to `#lumen-iterations`, mirrors review-ready
records to `#signals`, and mirrors recovery-critical records to `#alerts`.
Configure `LUMEN_SELF_ITERATION_ENABLED=false` to disable it or
`LUMEN_SELF_ITERATION_POLL_INTERVAL` to change the cadence. A ✅ reaction is a
delivery acknowledgement only; it never satisfies Anima's distinct signed
review requirements.

Each post preserves Anima's epistemic distinction: proposal source labels are
shown as caller claims, request provenance is not presented as claim truth, and
independent verification status and effective policy weight are displayed
separately.

`/sessions` is a read-only roster of recent agent sessions from governance's
`GET /v1/timeline`: harness, governance status, whether a resumable host
session is recorded (portal hub H0), and last activity. It starts and resumes
nothing; set `PORTAL_HUB_URL` to link the portal hub, which owns resume and
start. "Resumable" means only that the record holds enough to attempt one.
`/resume` is unrelated to sessions: it releases a governance pause through
`operator_resume_agent`.

The live HUD and `/status` read the fleet in one call:
`agent(action="list", include_metrics=true)` returns each agent's EISV with
its row. A row governance projected from the persisted state row
(`source: persisted_state`) is used as-is. A row built from a monitor loaded
in the governance process (`live_monitor`, `restored_monitor`) reports the
monitor's ODE state rather than the primary EISV `get_governance_metrics`
returns, so those agents, and any observed agent whose row has no full
reading, still get one per-agent `get_governance_metrics` call. An agent with
no state row shows as "no state".

`GOVERNANCE_OPERATOR_TOKEN` is separate from `GOVERNANCE_API_TOKEN` and is sent
as the `X-Unitares-Operator` header. Governance redacts other agents' UUIDs
from `list_agents` for non-operator callers and substitutes a display handle,
and a display handle is not a valid `agent_id` for `get_governance_metrics`.
Without the operator token the per-agent fallback cannot read anything and
the bridge logs how many rows were redacted.

### Reading #alerts from an agent

Alerts are embeds, which can't be copied or forwarded from a phone, and the
agent bots read only message text. When the operator asks an agent about "the
latest alert", the agent runs `scripts/read-alerts` (`--limit N`, `--since 2h`)
instead of asking for a paste. It sends only GETs, with the bridge's own token,
read from this checkout's `.env` and never from the caller's environment.
It reads only the configured guild's `#alerts` (or `BRIDGE_ALERTS_CHANNEL_ID`),
follows Discord's `before` cursor across up to 10 pages (1,000 posts) when
needed, keeps only posts the bridge bot made itself, links reply alerts (such
as Lumen self-iteration recovery notices) to the parent post they close,
honours `BRIDGE_ACK_EMOJI` (default `✅`) when marking posts seen by others,
and prints each alert fenced and labelled as data, because findings quote
agent-authored text. It starts, posts and acknowledges nothing. The bridge bot
needs Read Message History in `#alerts`; without it Discord returns no posts,
and the script says it cannot tell that apart from an empty channel.

The script runs this checkout's own virtualenv, `.venv/bin/python`, not
whatever `python` the caller has, so create it once in the checkout:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
```

### Delivery retries

The event and WebSocket feeds share one send loop design
(`src/bridge/delivery.py`):

- Every queued message carries a stable nonce, which Discord enforces. A retry
  after a reset or timeout returns the message that already landed instead of
  posting a duplicate.
- The first connection failure (DNS blip, refused, reset or timed-out
  connection) opens a circuit breaker. Sends pause and the failed message goes
  back on the queue. The next send probes after
  `BRIDGE_SEND_RETRY_BACKOFF_SECONDS` (default 1), doubling up to
  `BRIDGE_SEND_PROBE_MAX_SECONDS` (default 60). One success resumes normal
  sending.
- Messages to `#alerts` jump the queue, so an alert raised during an outage is
  the first thing delivered on recovery. A message that failed goes back to the
  front of its lane even if the queue has since filled. An alert put into a
  full queue evicts the oldest routine post (receipted as `send_queue_full`)
  instead of being dropped. Enqueueing never blocks the poll loop, so the
  liveness heartbeat stays fresh through an outage.
- A message still undeliverable `BRIDGE_SEND_MAX_AGE_SECONDS` (default 900)
  after it was queued is recorded as a `bridge.delivery_failed` receipt with
  reason `discord_unreachable`; a routine post that finds the queue full is
  recorded with reason `send_queue_full`.
- Rate limits and errors Discord actually returned keep their existing
  handling. The loop restarts itself after an unexpected error and logs it at
  error level. Queued messages live in memory, so a restart during an outage
  still loses them.

Direct sends outside the queue (Lumen offline/online notices, self-iteration
posts) retry only a connection that was never established, up to
`BRIDGE_SEND_ATTEMPTS` times (default 3). They carry no nonce, so a reset
after the request went out is not retried.

### Resident channels

Findings are routed by their author. Residents listed in
`BRIDGE_RESIDENT_FINDING_CHANNELS` (default `sentinel,doctor`) get a text
channel of their own in the `GOVERNANCE` category, created on startup; every
other resident's findings keep landing in the shared `#residents` feed. Set the
variable to an empty string to put everyone back on `#residents`.

Each finding is posted once, to one channel: its resident channel, or
`#alerts` instead when its severity is in `BRIDGE_FINDING_ALERT_SEVERITIES`
(default `high,critical`) and it is not one of the listed noisy pattern-hit
classes. Dismissed resolution findings are receipted, not posted. New-agent
and non-critical risk-threshold events are not posted for agents governance
tags `ephemeral` (see [docs/alert-attention.md](docs/alert-attention.md)), and
Lumen's drift-oscillation / trajectory-adjustment chatter goes to
`#lumen-sensors` instead of `#signals`.

Channel topics are declared in code and reconciled on every startup, so a
channel whose job changes stops advertising the old one. Set
`BRIDGE_SYNC_CHANNEL_TOPICS=false` to keep hand-edited topics instead. The bot
needs Manage Channels to rewrite a topic; without it the edit is logged and
skipped.

### Handing a finding to a dispatch agent

Off by default. When the first three variables below are set, Vigil's per-PR
stalled-draft-PR finding (`vigil_finding`, `finding_type=stalled_draft_pr`) is
also posted as a plain message that @-mentions a dispatch bot, so an agent is
started to look at the PR:

| Variable | Value |
|---|---|
| `BRIDGE_DISPATCH_HANDOFF_CHANNEL_ID` | Id of a channel where that dispatch bot starts sessions. |
| `BRIDGE_DISPATCH_HANDOFF_MENTION` | The dispatch bot as one user mention, `<@123456789>`. Not a role. |
| `BRIDGE_DISPATCH_HANDOFF_REPO_OWNERS` | GitHub owners whose PRs may be handed off, comma-separated. No wildcard. |
| `BRIDGE_DISPATCH_HANDOFF_VIGIL_AGENT_UUID` | *(Optional)* Canonical UUID of Vigil's governance agent. When set, only findings with server-verified provenance matching this UUID trigger a handoff; a malformed non-empty value disables handoff fail-closed. |
| `BRIDGE_DISPATCH_HANDOFF_FAMILY_ROUTES` | *(Optional)* `family=channel_id:bot_user_id`, comma-separated, for `anthropic`, `openai` and `google`. Sends a PR to the dispatch bot of the family that wrote it. A malformed value disables handoff. |
| `BRIDGE_DISPATCH_HANDOFF_BACKUP_FAMILY` | *(Optional)* One family from the routes above. Its bot is asked for a diagnosis when the default bot's own run fails. A family with no route, or routed to the default bot, disables handoff. |

**Which bot is asked:** with family routes set, the PR body's signed model picks
the bot, because a fix from the author's own family keeps the other families
free to review. That bot may fix the PR, but only when the Vigil UUID is also
pinned. An unsigned PR, an unknown model, a family with no route, or a family
whose bot was not found in its channel at startup goes to the default bot, for a
diagnosis only. So the default bot's own family needs a route too. A bot that is
found but offline is not detected.

**When that bot's run fails** (out of quota, crashed, reaped, or refused by its
hourly cap), the bridge asks the default bot once for a diagnosis and tells it
to leave any uncommitted work alone. It checks the last 24 hours of its own
requests every two minutes. It asks at most once: a crash or failed send loses
that diagnosis rather than repeating it. It does nothing when the run was stopped with
`!d stop` or a person has written in the thread. When the run
that failed was the default bot's own, the backup family's bot is asked instead;
with no backup set, nobody is. A failed diagnosis is not handed on again. The
bridge needs Read Message History in each of these channels.
See `src/bridge/dispatch_fallback.py`.

Each bot, the default one included, must be a server member that can read its
channel when the bridge starts; if that lookup fails, its route is off until
the next restart.

Each dispatch bot must also list this bridge's bot id in its own
`DISPATCH_TRIGGER_BOT_IDS`; otherwise the message starts nothing. Each handoff
starts an agent run, so turning this on is a spending decision.

**Provenance verification:** When `BRIDGE_DISPATCH_HANDOFF_VIGIL_AGENT_UUID` is
set, the bridge requires governance's server-stamped `provenance_verified` to be
`true` (strict boolean) and `verified_actor_agent_uuid` to match the configured
Vigil UUID (case-insensitively). That proves the finding was posted with a
credential bound to Vigil's agent UUID rather than self-asserted via
`agent_id=vigil`. When unset or empty (preserved for backward compatibility
until Vigil's scoped findings token is deployed), the bridge does not verify
finding origin: any holder of governance's shared HTTP token can emit a
matching finding and trigger the diagnose-only handoff.

The message is fixed text plus the repository, the PR number and the PR's
agent signature, each validated. The finding's own message and link are never
copied in, because the text becomes an agent's prompt. It always tells the agent
not to merge the PR or mark it ready. No other finding class is handed off, and which class is not
configurable. The finding's ordinary embed still posts to its usual channel.
See `src/bridge/dispatch_handoff.py`.

### Operator-managed channels

`DISCORD_LEASE_PLANE_PHASE_B_CHANNEL_ID` (optional) is the id of a channel the
operator creates and names. When it is set, Sentinel's lease-plane Phase B
transitions (`lease_plane_phase_b_finding`, and the older
`lease_plane_phase_b_transition`) arriving over the WebSocket are posted there
once, instead of to `#residents`/`#signals`; unset, they take that ordinary
route. They never page `#alerts`. The channel is looked up by id, so the
operator may rename it without a configuration change; the bridge never
creates, renames or deletes it, and the startup log prints the name it
resolved. The channel may stay quiet: governance's finding route accepts only
`*_finding` types, so a producer that sends the `_transition` name is rejected
at ingest.

Any other channel on the server that is not in the declared structure (for
example an old all-events feed) is left alone: the bridge neither posts to it
nor archives, renames or deletes it.

### Logging

The bridge logs to stderr unless `BRIDGE_LOG_PATH` names a file. With it set,
the bridge writes that file itself through a `WatchedFileHandler`, which
reopens the path after log rotation renames it. A process that only writes to
the stdout/stderr launchd opened at spawn keeps writing into the renamed
archive until it restarts. When `BRIDGE_LOG_PATH` is the file launchd's
`StandardOutPath`/`StandardErrorPath` already point at, move those to a
separate file, or every line is written twice.

Merging this alone does not stop the rotation gaps: the deployed launchd plist
has to set `BRIDGE_LOG_PATH` to an absolute path (and move its
`StandardOutPath`/`StandardErrorPath`) before the bridge stops writing into
the rotated archive.

httpx request lines are logged at WARNING and above only. A failing
governance or Lumen read logs WARNING on the first failure of a streak and on
every 20th after it, with the exception type, then one INFO line when the
streak ends.

## Run

```bash
unitares-bridge
# or
python -m bridge.bot
```

## Agent skill

[`skills/discord-bridge/SKILL.md`](skills/discord-bridge/SKILL.md) is the operating guide for agents that set up or run this bridge. It lived in the UNITARES server's `skills/` until 2026-09-27, where every install served it to every agent; it moved here because it describes this bridge, not the governance server. Its `source_files` are relative to the directory that holds your checkouts (`unitares-discord-bridge/src/...`). Load it into your agent the way you load other local skills.

## License

Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
