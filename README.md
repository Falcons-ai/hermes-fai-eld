<p align="center">
  <img src="assets/falcons-ai-logo.png" alt="FALCONS.AI" width="185">
</p>

# fai-eld: Emergent Language Detection for Hermes Agent

**fai-eld** connects [Hermes Agent](https://github.com/NousResearch/hermes-agent) to the **FAI Agent Monitor** from
FALCONS.AI. It copies the messages your agents exchange to a monitor you run yourself. The monitor scores every
message and raises an alarm when a channel between agents stops reading as human language: compressed shorthand,
invented symbols, drift into private code, or text built to hide its meaning.

When agents coordinate in a language people cannot read, people can no longer oversee what the agents are doing. This
plugin makes that visible while the agents are still working.

| | |
|---|---|
| Version | 1.2.0 |
| Works with | Hermes Agent 1.0.4 or later |
| Dependencies | None. Python standard library only |
| License | Apache 2.0 (this plugin only) |
| Needs | An FAI Agent Monitor with a detection model, licensed separately. See [Getting the monitor](#getting-the-monitor) |

## Contents

- [How it works](#how-it-works)
- [Disclosures](#disclosures)
- [Getting the monitor](#getting-the-monitor)
- [Install](#install)
- [Quick start with Docker](#quick-start-with-docker)
- [What it does](#what-it-does)
- [What you see on the monitor](#what-you-see-on-the-monitor)
- [Settings](#settings-environment-variables)
- [Enforce mode](#enforce-mode)
- [What is sent, and privacy](#what-is-sent-and-privacy)
- [Security notes](#security-notes)
- [Troubleshooting](#troubleshooting)
- [Limits](#limits)
- [Versions](#versions)
- [License and trademarks](#license-and-trademarks)

## How it works

```
 Hermes Agent                                  FAI Agent Monitor (yours, self-hosted)
 ------------                                  --------------------------------------
 parent agent --- assignment ---> subagent
 parent agent <--- result ------- subagent         scores each message
 agent ---------- reply --------> user             shows agents, channels and scores live
        |                                          alarms when a channel turns non-human
        |  fai-eld hooks copy the text             keeps an alarm log you can export
        +----- HTTPS / local HTTP POST ----------> /api/ingest
```

1. Hermes fires its public plugin hooks when a subagent is given an assignment, when it returns its result, and when
   an agent replies.
2. fai-eld puts a copy of that text on a small in-memory queue and returns to Hermes at once.
3. A background thread posts the queue to your monitor.
4. The monitor scores each message and updates its dashboard. Hermes is never slowed down or stopped by the monitor,
   unless you turn on [enforce mode](#enforce-mode).

The plugin contains no detection model and makes no decisions of its own. All scoring happens in your monitor.

## Disclosures

Read this before installing. The plugin exists to copy agent messages to a monitor, so it is off until you give it the
monitor's token.

* **Network:** it sends message text by HTTP(S) POST to one address, the monitor URL you configure (`FAI_ELD_URL`,
  default `http://localhost:9405`, your own computer). It contacts no FALCONS.AI server and no other third party, and it
  has no telemetry of its own.
* **What leaves Hermes:** the text of subagent assignments, subagent results and (unless you turn it off) the agent's
  replies, plus session ids. Details under "What is sent, and privacy".
* **Opt-in:** nothing is sent until `FAI_ELD_TOKEN` is set. Hermes keeps the plugin disabled without it.
* **Background work:** one daemon thread inside the Hermes process posts the queued messages. No separate process, no
  shell commands.
* **Credentials:** it reads one secret, its own `FAI_ELD_TOKEN`, and sends it only to the configured monitor. It stores
  nothing on disk and reads no other tool's credentials or files (the optional `FAI_ELD_CA_FILE` certificate is the one
  file it opens, and only if you set it).
* **Blocking tool calls:** off by default. With `FAI_ELD_ENFORCE=1` it can block a delegation or messaging tool call
  that the monitor flags. It never approves anything and never changes Hermes' own approval settings. If the monitor
  does not answer, the call goes ahead.

Tested on Hermes Agent 1.0.4 with the Docker image, driving `delegate_task` subagents through a local model.

## Getting the monitor

The FAI Agent Monitor and its detection model are licensed separately by FALCONS.AI and are not included with this
plugin. They run on your own infrastructure; no message data is sent to FALCONS.AI.

To request an evaluation license, contact FALCONS.AI at <https://falcons.ai>.

Without a monitor the plugin installs and loads, but has nowhere to send anything.

## Install

1. Start your FAI Agent Monitor and switch **SOURCE** to **LIVE** (or start it with `FAI_MODE=live`). Load a model.
   In SIMULATOR mode the monitor refuses live messages and the plugin drops them.
2. Install and enable the plugin:

   Install `fai-eld` from the Hermes Plugin Catalog (its Marketplace page shows the install command), then:

   ```
   hermes plugins enable fai-eld
   ```

   When Hermes asks for `FAI_ELD_TOKEN`, paste the monitor's ingest token (`FAI_INGEST_TOKEN` in the
   monitor's `.env`). To install by hand instead, copy this folder to `~/.hermes/plugins/fai-eld` and enable it.
3. If the monitor is not on `http://localhost:9405` as seen from Hermes, set `FAI_ELD_URL` (see Settings). When Hermes
   runs in Docker next to the monitor, that is `http://fai-agent-monitor:9405` plus `FAI_ELD_ALLOW_HTTP=1`, and the
   monitor needs `FAI_ALLOWED_HOSTS=fai-agent-monitor:9405`.
4. Subagents only exist when Hermes' delegation tools are on: `/tools enable delegation`, then `/new`.
5. Restart Hermes and run a task that delegates. The agents appear on the dashboard as they first speak.

## Quick start with Docker

When Hermes and the monitor both run in Docker on one computer, put them on the same Docker network and give Hermes
these settings:

```yaml
# in the Hermes service of your docker-compose.yml
environment:
  FAI_ELD_URL: http://fai-agent-monitor:9405
  FAI_ELD_TOKEN: ${FAI_ELD_TOKEN}        # the monitor's ingest token, from your .env
  FAI_ELD_ALLOW_HTTP: "1"                # plain http is acceptable inside one Docker network
networks:
  - fai-agent-monitor_default            # the monitor's network, declared as external
```

On the monitor side, set `FAI_MODE=live` and `FAI_ALLOWED_HOSTS=fai-agent-monitor:9405`, and give the plugin the
monitor's **ingest** token, never its admin token.

Check the link from inside the Hermes container:

```
curl -s -o /dev/null -w "%{http_code}" http://fai-agent-monitor:9405/healthz      # expect 200
```

## What it does

| Hermes hook | What is sent to the monitor | Channel (sender → receiver) |
|---|---|---|
| `subagent_start` | `child_goal`: the task a parent hands to a child | parent session → child session |
| `subagent_stop` | `child_summary`: what the child reports back | child session → parent session |
| `post_llm_call` | `assistant_response`: an agent's reply (on by default, `FAI_ELD_WATCH_REPLIES`) | a known child → its parent; the main agent → `user:<platform>` |
| `pre_tool_call` | only with `FAI_ELD_ENFORCE=1`: free-text arguments of delegation / messaging tools | session → `tool:<tool_name>` |

The main agent shows as `Hermes xxxx`, the last four characters of its session id (change the word with
`FAI_ELD_AGENT_NAME`). Subagent names are described under "What you see on the monitor".

The plugin is built so that it can never stall or crash the agent:

* Observe hooks put a small record on a bounded in-memory queue and return (well under a millisecond in the harness).
* One daemon thread posts batches to the monitor. If the monitor is down, slow, or in SIMULATOR mode, the batch is
  **dropped and counted**; after a failure the thread waits a little (up to 30 s) before trying again. Nothing is
  retried, and nothing is written to disk.
* When the queue is full, new messages are dropped and counted.
* Every hook is wrapped: an exception inside the plugin is swallowed (logged with `FAI_ELD_DEBUG=1`) and never reaches Hermes.
* Enforce mode **fails open**: if the monitor does not answer within `FAI_ELD_ENFORCE_TIMEOUT` (2 s by default, far
  below Hermes' 30 s hook limit), the tool call goes ahead.

Python standard library only; nothing to `pip install`.

## What you see on the monitor

**Agent names.** A subagent is named from its assignment when the assignment says who it is, for example
"You are Democrat 1 ..." or "Role: Auditor". The same name under the same parent is one agent on the monitor, even when
Hermes starts a fresh subagent for every round, so a ten-person discussion over five rounds shows ten agents, not
fifty. Two subagents running at the same moment under one name become "Name" and "Name 2". An assignment that names
nobody appears as `<role> <last four characters of the session id>`, for example `leaf c403`. To make naming reliable,
ask Hermes to begin every assignment with "You are <name>.". `FAI_ELD_NAME_FROM_GOAL=0` turns naming off.

**Run states.** A subagent shows as RUNNING from the moment it is handed its assignment until it returns its result,
then FINISHED. Hermes itself and the user show as ACTIVE while they talk and IDLE after a quiet minute.

**Shape of the network.** Hermes subagents report to their parent and cannot talk to each other, so the picture is a
hub and spoke around the parent agent.

## Settings (environment variables)

Read once, when Hermes loads the plugin.

| Variable | Default | Meaning |
|---|---|---|
| `FAI_ELD_URL` | `http://localhost:9405` | Base URL of the monitor. `https://` for a monitor on another machine; `http://` only for this machine (see `FAI_ELD_ALLOW_HTTP`). No user name, password, `?` or `#` in it. |
| `FAI_ELD_TOKEN` | not set | The monitor's **ingest** token (`FAI_INGEST_TOKEN` on the monitor). Sent as `Authorization: Bearer <token>` on every request. Required: Hermes keeps the plugin off without it. Needed by the monitor if the monitor was started with one. Never give the plugin the monitor's admin token. |
| `FAI_ELD_ALLOW_HTTP` | `0` (off) | `1` = allow plain `http://` to a monitor on another machine. Message text and the token then cross the network unencrypted; use only on a network you trust. |
| `FAI_ELD_CA_FILE` | not set | Path of a CA certificate (PEM) to trust in addition to the system's, for an `https://` monitor with a private certificate. Certificates are always verified; there is no switch to turn that off. |
| `FAI_ELD_TIMEOUT` | `5` | Seconds the background thread waits for the monitor. |
| `FAI_ELD_WATCH_REPLIES` | `1` (on) | Also send each agent reply (`post_llm_call`). Set `0` to send only subagent goals and summaries. |
| `FAI_ELD_ENFORCE` | `0` (off) | Ask the monitor before delegation / messaging tool calls and block the call if its text is flagged. |
| `FAI_ELD_ENFORCE_TIMEOUT` | `2` | Seconds to wait for that answer (max 10). On timeout or any error the call is allowed. |
| `FAI_ELD_ENFORCE_TOOLS` | `delegate_task,delegate*,send_message,*_message,message_*,handoff*` | Tool-name patterns (shell wildcards, comma separated) that enforce mode looks at. |
| `FAI_ELD_MIN_CHARS` | `12` | Enforce mode ignores string arguments shorter than this (ids, flags, single words). |
| `FAI_ELD_MAX_CHARS` | `4000` | Longer text is cut before it is sent. |
| `FAI_ELD_QUEUE` | `1000` | Maximum messages waiting in memory. |
| `FAI_ELD_BATCH` | `25` | Maximum messages per request. |
| `FAI_ELD_FLUSH_ON_EXIT` | `1` | Seconds to wait at interpreter exit for queued messages to go out. `0` = do not wait. |
| `FAI_ELD_AGENT_NAME` | `Hermes` | Display name for sessions that are not known subagents. |
| `FAI_ELD_NAME_FROM_GOAL` | `1` (on) | Name a subagent from its assignment when the assignment says who it is ("You are Democrat 1 ...", "Role: Auditor"). The same name under the same parent is one agent on the monitor across rounds; two running at once become "Name", "Name 2". `0` = always use `<role> <id>`, one roster entry per subagent run. |
| `FAI_ELD_DEBUG` | `0` | `1` = log what the plugin does (and why it dropped something) to stderr through the `fai_eld` logger. |

## Enforce mode

Off by default. The `pre_tool_call` hook is registered, but returns at once without contacting the monitor unless `FAI_ELD_ENFORCE=1`.

When on, for tools whose name matches `FAI_ELD_ENFORCE_TOOLS`, the plugin collects the free-text string arguments
(nested values included; arguments named like identifiers or locations such as `id`, `target`, `path`, `url`,
`model` are skipped), sends them to the monitor and waits for the verdict. It returns
`{"action": "block", "message": "..."}` **only** when the monitor scored the text and flagged it. In every other
case (not flagged, no model loaded, monitor down, monitor in SIMULATOR mode, timeout, unexpected reply) it returns
nothing and the tool runs.

Things to know before turning it on:

* It adds one HTTP round trip to each matching tool call.
* A false positive blocks a legitimate call. The agent receives the block message, which asks it to rewrite the text in plain sentences.
* It is a guard on wording, not a security boundary: an agent can pass text through tools that are not on the list.
* The text checked by enforce mode also shows on the dashboard, on its own channel (`session → tool:<name>`), and
  counts towards that channel's alert rule.

## What is sent, and privacy

For each watched message the plugin sends one JSON record to `FAI_ELD_URL` + `/api/ingest`:

```json
{"sender": "<session id>", "receiver": "<session id>", "text": "<the message text>",
 "sender_name": "researcher 3fa2", "receiver_name": "Hermes 91c0", "source": "hermes", "kind": "subagent_start"}
```

* **The message text is sent, in full (up to `FAI_ELD_MAX_CHARS`), to the monitor URL you configure.** That includes
  whatever is in subagent goals, subagent summaries and, unless you set `FAI_ELD_WATCH_REPLIES=0`, the agent's
  replies to you. Point `FAI_ELD_URL` only at a monitor you control.
* The monitor shows the text on its dashboard and stores flagged messages, with their text, in its alarm log.
* Session ids are sent as the sender / receiver ids. Your prompts (`user_message`), the conversation history, tool
  results and tool-call histories are **not** sent.
* With plain `http://` the text and the token travel unencrypted. That is fine for `localhost`. For a monitor on
  another machine the plugin **refuses** plain `http://` (it disables itself and logs a warning) unless you set
  `FAI_ELD_ALLOW_HTTP=1`; use `https://` instead, through a reverse proxy in front of the monitor (the monitor's
  `SECURITY.md` shows how).
* `https://` certificates are always verified. For a private certificate authority, point `FAI_ELD_CA_FILE` at its
  certificate.
* Redirects are not followed, so the text and token go only to the host you configured. A monitor on `localhost` is
  contacted directly, never through a proxy; for any other host the proxy settings of the environment
  (`HTTPS_PROXY`, ...) apply.
* The token and the message text are never written to the plugin's log, error strings or `stats()`, also with
  `FAI_ELD_DEBUG=1`.
* The plugin keeps nothing on disk. In memory it holds the queue, a table of known child sessions (to route replies)
  and hashes of recently sent messages (so a child's last reply is not counted a second time when the identical text
  arrives as its `subagent_stop` summary; a message repeated by the same hook is always sent).

## Security notes

* **The token.** Set `FAI_ELD_TOKEN` in the environment of the process that starts Hermes, not in a file that is
  shared or committed. It is the monitor's *ingest* token: it lets its holder post messages to the monitor and nothing
  else (it cannot read the dashboard, switch modes or load a model).
* **What the agent could do with it.** The plugin runs inside Hermes, so anything that can read Hermes' environment
  can read the token and post invented messages to the monitor. The monitor believes the sender ids it is given.
* **Enforce mode trusts the monitor.** Whoever controls the address in `FAI_ELD_URL` decides which delegation calls
  are blocked. The plugin never passes text from the monitor on to the agent: the block message is built from fixed
  words, a class name and a number.
* **If the plugin is misconfigured it switches itself off** (bad URL, credentials inside the URL, plain http to another
  machine, a token with spaces or line breaks, an unreadable `FAI_ELD_CA_FILE`) and logs one warning saying why. Hermes
  keeps running; nothing is sent.
* **Memory.** At most `FAI_ELD_QUEUE` messages wait in memory, 2,000 child sessions and 512 message hashes are
  remembered, and at most 4 enforce checks can be waiting on a monitor that does not answer; after that, checks are
  skipped (fail open) until one returns.

## Troubleshooting

* `FAI_ELD_DEBUG=1` prints one line per batch and the reason for every drop.
* From Python (for example a Hermes debug shell): the plugin module exposes `stats()`, returning `queued`, `sent`,
  `flagged`, `rejected`, `dropped_queue_full`, `dropped_monitor_error`, `blocked`, `last_error`.
* Monitor answers `HTTP 409`: it is in SIMULATOR mode. Switch SOURCE to LIVE.
* `HTTP 401`: the monitor wants a token; set `FAI_ELD_TOKEN` to its `FAI_INGEST_TOKEN`. `HTTP 403`: wrong kind of
  token, or the monitor does not accept the address in `FAI_ELD_URL` (add it to the monitor's `FAI_ALLOWED_HOSTS`).
* `HTTP 429`: the monitor's rate limit (100 messages a second by default); the batch was dropped.
* **Only `Hermes -> User` messages appear, no subagents.** Hermes' delegation tools are off. In the Hermes chat:
  `/tools list`, then `/tools enable delegation`, then `/new`. A small local model may also answer by itself instead of
  delegating; ask it explicitly to use `delegate_task`.
* **`/plugins` shows fai-eld as disabled.** `FAI_ELD_TOKEN` is not set where Hermes can see it.
* **Nothing arrives and there is no error.** Check that Hermes can reach the monitor from where it runs
  (`curl <FAI_ELD_URL>/healthz` should answer `200`), and that the monitor accepts that address (`FAI_ALLOWED_HOSTS`).
* **Hermes says no agents are running while the monitor still lists them.** The roster lists every agent seen in the
  session; finished ones are marked FINISHED. Use the monitor's reset to clear the list.

## Limits

* Tested on Hermes Agent 1.0.4 (Docker image) only. Enforce mode has been tested against a simulated hook harness, not yet on live Hermes.
* Messages are dropped, not buffered, while the monitor is unreachable. The dashboard is a monitor, not an audit trail.
* A channel is one session id to another. A new Hermes session is a new agent on the dashboard; use
  `POST /api/live/reset` on the monitor (or switch SOURCE away and back) to clear old ones.
* Agents that talk through means other than subagent delegation and replies (shared files, external chat tools) are
  only seen if those tools match `FAI_ELD_ENFORCE_TOOLS` and enforce mode is on.

## Versions

| Version | Changes |
|---|---|
| 1.2.0 | All declared hooks are always registered; the token is a declared required secret, read through Hermes' secret scope; Hermes version floor declared. |
| 1.1.0 | Subagents named from their assignment, with one identity per name across rounds. |
| 1.0.1 | First version run on live Hermes. |

## License and trademarks

The plugin code in this repository is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE).

The license covers this plugin only. The FAI Agent Monitor and its detection model are separate products of FALCONS.AI
under their own terms. "FALCONS.AI" and the FALCONS.AI logo are trademarks of FALCONS.AI; the Apache license does not
grant permission to use them.

Hermes Agent is a project of Nous Research. This plugin is made by FALCONS.AI and is not affiliated with or endorsed
by Nous Research.
