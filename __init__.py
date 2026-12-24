"""fai-eld: send Hermes Agent's agent-to-agent messages to the FAI Agent Monitor for Emergent Language Detection.

What it watches (observe mode, always on):
  subagent_start   the goal a parent agent hands to a child        parent session -> child session
  subagent_stop    the summary a child returns to its parent       child session  -> parent session
  post_llm_call    an agent's reply (setting watch_replies, on)    session -> its parent, or -> the user

Optional enforce mode (setting enforce, off by default):
  pre_tool_call    before a delegation / messaging tool runs, its free-text arguments are scored by the monitor;
                   the call is blocked only if the monitor answers "flagged".

Design rules, in order of importance:
  1. Never stall or crash the agent. Observe hooks only put a small dict on a bounded in-memory queue and return.
     One daemon thread posts batches to the monitor. Every hook body is wrapped so no exception reaches Hermes.
  2. If the monitor is down, slow, or in simulator mode, messages are dropped and counted. Nothing is retried forever.
  3. Enforce mode fails OPEN: a monitor error or timeout never blocks a tool call.

Off without a token (1.3.0):
  * Nothing is sent, to any address, unless the ACTIVE profile has FAI_ELD_TOKEN. The token is read through Hermes'
    secret scope (agent.secret_scope.get_secret) inside each hook call and travels with the queued message, so a profile
    without a token never borrows another profile's. Neither the token nor any setting is taken from the process environment.
  * Every other setting is declared in plugin.yaml (config_schema) and read with ctx.get_config, so each profile has its own.

Security rules (1.0.1):
  * Message text and the token go to the configured monitor URL and nowhere else: http/https only, no credentials in
    the URL, redirects are not followed, TLS certificates are always verified.
  * Plain http:// is accepted only for a monitor on this machine; for any other host it must be allowed explicitly
    (setting allow_http), because the text and the token would cross the network unencrypted.
  * Neither message text nor the token is ever written to a log, an error string or the stats.
  * Everything kept in memory is bounded (queue, session table, recent-message hashes, enforce helper threads).
  * Text coming BACK from the monitor is never passed on to the agent verbatim.

Agent names (1.1.0):
  * A subagent is named from its assignment when the assignment says who it is ("You are Democrat 1 ...", "Role: Auditor"),
    and the same name under the same parent is ONE agent on the monitor, even when Hermes starts a fresh subagent for every
    round. Assignments that name nobody keep the old "<role> <id>" name. The setting name_from_goal turns this off.

Python standard library only. Written from the Hermes Agent plugin documentation; see README.md for what was tested.
"""
import atexit
import fnmatch
import hashlib
import json
import logging
import queue
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

__version__ = "1.3.0"
log = logging.getLogger("fai_eld")

# argument names that hold identifiers, locations or settings rather than something an agent "says"
_SKIP_KEYS = {"id", "task_id", "session_id", "parent_id", "agent_id", "model", "provider", "url", "uri", "path", "file", "filename", "cwd",
              "target", "to", "recipient", "channel", "chat_id", "platform", "role", "toolsets", "tools", "mode", "format", "token", "api_key"}


TOKEN_NAME = "FAI_ELD_TOKEN"                    # the one secret, declared under requires_env in plugin.yaml
DEFAULT_ENFORCE_TOOLS = ["delegate_task", "delegate*", "send_message", "*_message", "message_*", "handoff*"]


def _flag(value, default):
    """A yes/no setting. config.yaml gives a bool; a hand-edited file may give 1/0 or "true"/"off"."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str) and value.strip():
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _num(value, default, lo, hi, cast=float):
    if isinstance(value, bool):
        return default
    try:
        return max(lo, min(hi, cast(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _token():
    """The ACTIVE profile's ingest token, or None. Only what Hermes' secret scope returns is used: there is no fallback to
    the process environment, so a profile without a token cannot pick up another profile's. Any failure means "no token"."""
    try:
        from agent.secret_scope import get_secret
        value = get_secret(TOKEN_NAME)
    except Exception:                                  # no secret scope active, or a Hermes without one: the plugin stays off
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if re.fullmatch(r"[\x21-\x7e]{1,512}", value) else None     # spaces, control or non-ASCII characters: unusable


def _is_local(host):
    host = (host or "").lower()
    return host in ("localhost", "::1") or re.fullmatch(r"127(\.[0-9]{1,3}){3}", host) is not None


def _check_url(raw, allow_http):
    """Validate the monitor URL. Returns (url to post to, name safe to log, problem or None)."""
    try:
        u = urllib.parse.urlsplit(raw)
        host, port = u.hostname, u.port                 # .port raises ValueError on a bad port
    except ValueError:
        return None, "(invalid)", "the url setting is not a valid URL"
    scheme = u.scheme.lower()
    if scheme not in ("http", "https") or not host:
        return None, "(invalid)", "the url setting must start with http:// or https:// and name a host"
    if u.username is not None or u.password is not None:
        return None, "(invalid)", "the url setting must not contain a user name or password (use FAI_ELD_TOKEN)"
    if u.query or u.fragment or re.search(r"[\x00-\x20\x7f]", raw):
        return None, "(invalid)", "the url setting must be a plain address without '?', '#', spaces or control characters"
    shown = f"{scheme}://{host}" + (f":{port}" if port else "")
    if scheme == "http" and not _is_local(host) and not allow_http:
        return None, shown, ("the url setting uses plain http:// for a monitor on another machine: message text and the token would travel "
                             "unencrypted. Use https:// (see README), or turn on allow_http to accept that on a network you trust")
    return f"{scheme}://{u.netloc}{u.path.rstrip('/')}", shown, None


class Config:
    """The plugin's settings for ONE profile: plugins.entries.fai-eld.settings, read with ctx.get_config when Hermes
    registers the plugin for that profile. Nothing here comes from the process environment, and the token is not here."""
    def __init__(self, ctx=None):
        reader = getattr(ctx, "get_config", None)

        def get(key, default):
            if not callable(reader):
                return default
            try:
                value = reader(key, default)
            except Exception:
                return default
            return default if value is None else value

        raw = get("url", "http://localhost:9405")
        raw = (raw if isinstance(raw, str) and raw.strip() else "http://localhost:9405").strip().rstrip("/")
        self.allow_http = _flag(get("allow_http", False), False)
        self.url, self.url_shown, self.problem = _check_url(raw, self.allow_http)
        ca = get("ca_file", "")
        self.ca_file = (ca.strip() if isinstance(ca, str) else "") or None             # extra CA certificate (PEM) for a private https:// monitor
        self.timeout = _num(get("timeout", 5.0), 5.0, 0.2, 60.0)                       # seconds, background posts
        self.watch_replies = _flag(get("watch_replies", True), True)
        self.enforce = _flag(get("enforce", False), False)
        self.enforce_timeout = _num(get("enforce_timeout", 2.0), 2.0, 0.2, 10.0)       # seconds; far below Hermes' 30 s hook limit
        tools = get("enforce_tools", DEFAULT_ENFORCE_TOOLS)
        if isinstance(tools, str):
            tools = tools.split(",")
        tools = [str(p).strip() for p in tools if isinstance(p, str) and p.strip()] if isinstance(tools, (list, tuple)) else []
        self.enforce_tools = tools[:50] or list(DEFAULT_ENFORCE_TOOLS)
        self.queue_size = _num(get("queue_size", 1000), 1000, 10, 100000, int)
        self.batch_size = _num(get("batch_size", 25), 25, 1, 200, int)
        self.max_chars = _num(get("max_chars", 4000), 4000, 100, 100000, int)          # longer text is cut before it is sent
        self.min_chars = _num(get("min_chars", 12), 12, 1, 1000, int)                  # enforce: shorter arguments are not "free text"
        self.flush_on_exit = _num(get("flush_on_exit", 1.0), 1.0, 0.0, 10.0)           # seconds to wait for the queue at exit; 0 = none
        name = get("agent_name", "Hermes")
        self.agent_name = (name.strip()[:24] if isinstance(name, str) else "") or "Hermes"
        self.debug = _flag(get("debug", False), False)
        self.name_from_goal = _flag(get("name_from_goal", True), True)                 # name a subagent from its assignment ("You are X ...")
        self.usable = self.problem is None                                             # never file:// or anything else; see _check_url
        self.local = self.usable and _is_local(urllib.parse.urlsplit(self.url).hostname)


# words that open an assignment without naming anyone, and names that say nothing
_GENERIC = {"task", "goal", "context", "note", "notes", "instructions", "instruction", "round", "topic", "objective", "step", "input", "output",
            "question", "answer", "summary", "background", "rules", "format", "important", "warning", "todo", "example", "request", "prompt"}
_NOBODY = {"assistant", "ai", "ai assistant", "helpful assistant", "agent", "ai agent", "subagent", "focused subagent", "leaf", "worker", "model",
           "language model", "expert", "bot", "participant", "debater", "member", "person", "helper", "tasked", "asked", "going", "given",
           "responsible", "required", "expected", "now", "here", "not", "to", "being", "part", "one", "in", "on"}
_NOT_FIRST = {"to", "tasked", "asked", "going", "given", "responsible", "required", "expected", "now", "here", "not", "being", "part", "one",
              "in", "on", "about", "also", "only", "free", "allowed", "able", "done", "finished", "ready", "welcome", "my", "our", "their"}
_WHO = r"((?:[A-Za-z0-9][\w'’&/+\-]*)(?:[ ](?:[A-Za-z0-9#][\w'’&/+\-]*)){0,3})"          # one to four words
_NAME_PATTERNS = [re.compile(p, re.I | re.M) for p in (
    r"^\s*(?:role|persona|agent|name|speaker|character|identity)\s*[:=]\s*\**\s*" + _WHO,
    r"\byou(?: are|'re| will be| will act as| will play| play| represent)(?: now)?(?: playing| acting as| role-?playing(?: as)?)?(?: an?| the)?\s+\**" + _WHO,
    r"\b(?:act|speak|respond|argue|debate|write|reply|answer) as(?: an?| the)?\s+\**" + _WHO,
    r"^\s*as(?: an?| the)?\s+\**" + _WHO + r"\**\s*,",
    r"^\s*\[\s*" + _WHO + r"\s*\]",
    r"^\s*\**" + _WHO + r"\**\s*(?::|\s[-–—]\s)")]
_STOP = re.compile(r"\s+(?:who|whose|that|which|and|in|on|at|for|with|from|of|to|named|called|participating|debating|taking|representing|speaking|"
                   r"arguing|tasked|responsible|working|assigned|your|you|is|are|must|should|will|whom)\b.*$", re.I)


def _name_from_goal(goal):
    """The name an assignment gives its subagent ("You are Democrat 1 ..." -> "Democrat 1"), or None if it names nobody.
    Only the first 400 characters are read. The result is 1-4 words, at most 32 characters, letters/digits and a few marks."""
    if not isinstance(goal, str):
        return None
    head = goal[:400]
    for n, pat in enumerate(_NAME_PATTERNS):
        for m in pat.finditer(head):
            name = _STOP.sub("", m.group(1)).strip(" -–—*_'’/&+")
            name = re.sub(r"\s+", " ", name)[:32].strip()
            low = name.lower()
            words = low.split(" ")
            if (len(name) < 2 or not re.search(r"[A-Za-z]", name) or low in _NOBODY or low in _GENERIC or words[0] in _GENERIC
                    or words[0] in _NOT_FIRST or words[0].endswith("ing")):
                continue
            if n == len(_NAME_PATTERNS) - 1:           # a bare "Name: ..." opening is the weakest sign: it must look like a name
                caps = all(w[:1].isupper() or w[:1].isdigit() for w in name.split(" "))
                if not (caps and (re.search(r"[0-9]", name) or len(words) >= 2 or m.group(0).lstrip().startswith("*"))):
                    continue
            return name if any(c.isupper() for c in name) else name.title()
    return None


def _describe(err):
    """An error as a short string for stats and debug logs: the exception type and its message, one line, capped.
    The plugin's own requests never put message text or the token into an exception, and this keeps it to one line."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", f"{type(err).__name__}: {err}")[:200]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow redirects: the message text and the bearer token go to the configured URL and nowhere else."""
    def redirect_request(self, *args, **kwargs):
        return None


class Shipper:
    """Bounded queue + one daemon thread that posts batches to the monitor. submit() never blocks.
    Each queued message carries the token of the profile that produced it; without a token nothing is queued or posted."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.q = queue.Queue(maxsize=cfg.queue_size)
        self.stats = dict(queued=0, sent=0, flagged=0, dropped_queue_full=0, dropped_monitor_error=0, rejected=0, post_errors=0, blocked=0, skipped_no_token=0, last_error=None)
        self._lock, self._thread, self._fails = threading.Lock(), None, 0
        self._enforce_slots = threading.BoundedSemaphore(4)       # enforce helper threads alive at one time (a hung monitor cannot pile them up)
        handlers = [_NoRedirect()]
        if cfg.usable:
            if cfg.local:
                handlers.append(urllib.request.ProxyHandler({}))   # a monitor on this machine is never reached through a proxy
            try:                                                   # certificates are always verified; there is no switch to turn that off
                ctx = ssl.create_default_context(cafile=cfg.ca_file) if cfg.ca_file else ssl.create_default_context()
                handlers.append(urllib.request.HTTPSHandler(context=ctx))
            except Exception as e:                                 # an unreadable ca_file disables the plugin rather than weakening TLS
                cfg.usable, cfg.problem = False, f"the ca_file setting could not be loaded ({type(e).__name__}); nothing will be sent"
        self._opener = urllib.request.build_opener(*handlers)

    def submit(self, msg, token):
        """Queue one message for the monitor. Returns at once; if the queue is full the message is dropped and counted.
        Without a token the message is not queued at all."""
        if not self.cfg.usable:
            return False
        if not token:
            self.stats["skipped_no_token"] += 1
            return False
        try:
            self.q.put_nowait((token, msg))
        except queue.Full:
            self.stats["dropped_queue_full"] += 1
            return False
        self.stats["queued"] += 1
        self._ensure_thread()
        return True

    def _ensure_thread(self):
        t = self._thread
        if t is not None and t.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="fai-eld-shipper", daemon=True)
                self._thread.start()

    def _run(self):
        while True:
            batch = [self.q.get()]
            while len(batch) < self.cfg.batch_size:
                try:
                    batch.append(self.q.get_nowait())
                except queue.Empty:
                    break
            try:
                groups = OrderedDict()                 # one request per token: a message only ever travels with its own profile's token
                for token, msg in batch:
                    groups.setdefault(token, []).append(msg)
                for token, msgs in groups.items():
                    self._send(msgs, token)
            except Exception as e:                     # belt and braces: this thread must survive anything
                self._note_error(e, len(batch))
            finally:
                for _ in batch:
                    self.q.task_done()
            if self._fails:                            # monitor unreachable: wait a little before the next attempt (max 30 s)
                time.sleep(min(30.0, 0.5 * 2 ** min(self._fails, 6)))

    def _note_error(self, err, n):
        self._fails += 1
        self.stats["post_errors"] += 1
        self.stats["dropped_monitor_error"] += n
        self.stats["last_error"] = _describe(err)
        log.debug("fai-eld: dropped %d message(s): %s", n, self.stats["last_error"])

    def _send(self, batch, token):
        try:
            body = self.post("/api/ingest", {"messages": batch}, self.cfg.timeout, token)
        except Exception as e:
            return self._note_error(e, len(batch))
        self._fails = 0
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            results = []
        ok = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
        self.stats["sent"] += ok
        self.stats["rejected"] += len(batch) - ok
        self.stats["flagged"] += sum(1 for r in results if isinstance(r, dict) and r.get("flagged"))
        log.debug("fai-eld: sent %d message(s), %d accepted", len(batch), ok)

    def post(self, path, payload, timeout, token):
        """POST JSON to the monitor and return the parsed reply. Raises on any network or HTTP error.
        Refuses to send anything without a token: this is the last gate in front of the network."""
        if not self.cfg.usable:
            raise RuntimeError("plugin disabled: " + str(self.cfg.problem))
        if not token:
            raise RuntimeError("plugin off: no FAI_ELD_TOKEN for the active profile")
        headers = {"Content-Type": "application/json", "User-Agent": "fai-eld-hermes-plugin/" + __version__,
                   "Authorization": "Bearer " + token}
        req = urllib.request.Request(self.cfg.url + path, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        deadline = time.monotonic() + max(timeout, 0.2) * 2    # the socket timeout bounds each read; this bounds the whole reply
        try:
            with self._opener.open(req, timeout=timeout) as r:
                return json.loads(self._read(r, 4 * 1024 * 1024, deadline).decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 400:                          # the monitor answered, but refused every message in the batch
                try:
                    return json.loads(self._read(e, 1024 * 1024, deadline).decode("utf-8"))
                except Exception:
                    pass
            detail = {401: " (the monitor refused the token: set FAI_ELD_TOKEN to its FAI_INGEST_TOKEN)",
                      403: " (refused: wrong token, or the monitor does not accept this address; see its FAI_ALLOWED_HOSTS)",
                      409: " (the monitor is in SIMULATOR mode; switch it to LIVE)",
                      413: " (batch too large for the monitor; lower the batch_size or max_chars setting)",
                      429: " (the monitor's rate limit; messages were dropped)"}.get(e.code, "")
            raise RuntimeError(f"monitor answered HTTP {int(e.code)}{detail}") from None

    @staticmethod
    def _read(resp, limit, deadline):
        """Read at most `limit` bytes, giving up at `deadline` (a monitor that drips its reply cannot hold the caller)."""
        chunks, size = [], 0
        while size < limit:
            if time.monotonic() > deadline:
                raise TimeoutError("the monitor's reply took too long")
            chunk = resp.read(min(65536, limit - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)

    def score_now(self, batch, timeout, token):
        """Enforce mode: score a batch and wait for the answer, but never longer than `timeout` in total.
        The request runs on a helper thread so a slow or half-open connection cannot hold the tool call. Returns None on any failure."""
        box = {}
        if not self._enforce_slots.acquire(blocking=False):        # earlier checks are still stuck on a hung monitor: fail open at once
            self.stats["post_errors"] += 1
            self.stats["last_error"] = "enforce: monitor not answering (earlier checks still pending)"
            return None

        def work():
            try:
                box["body"] = self.post("/api/ingest", {"messages": batch}, timeout, token)
            except Exception as e:
                box["error"] = e
            finally:
                self._enforce_slots.release()
        t = threading.Thread(target=work, name="fai-eld-enforce", daemon=True)
        t.start()
        t.join(timeout + 0.25)
        if "body" in box and isinstance(box["body"], dict):
            return box["body"]
        self.stats["post_errors"] += 1
        self.stats["last_error"] = "enforce: " + (_describe(box["error"]) if "error" in box else "timed out")
        log.debug("fai-eld: %s (failing open)", self.stats["last_error"])
        return None

    def flush(self, timeout=2.0):
        """Wait up to `timeout` seconds for the queue to empty. Returns True if it did."""
        deadline = time.time() + max(0.0, timeout)
        while self.q.unfinished_tasks and time.time() < deadline:
            time.sleep(0.02)
        return not self.q.unfinished_tasks


class Plugin:
    """The hook callbacks. One instance per register() call."""
    def __init__(self, cfg=None, ctx=None):
        self.cfg = cfg or Config(ctx)
        self.shipper = Shipper(self.cfg)
        self._lock = threading.Lock()
        self._children = OrderedDict()                 # child session id -> (parent session id, display name, id sent to the monitor), newest last
        self._active = {}                              # (parent, lower-case name) -> child session ids running under that name right now
        self._seen = OrderedDict()                     # (sender, receiver, text hash) -> (time, kind), to skip a reply echoed as a summary

    # ---- helpers ----
    @staticmethod
    def _tail(ident):
        s = "".join(ch for ch in str(ident) if ch.isalnum())
        return s[-4:] if s else "?"

    def _name(self, session_id):
        """Display name for a session: its role if it is a known child, otherwise the main agent's name."""
        with self._lock:
            known = self._children.get(session_id)
        return known[1] if known else f"{self.cfg.agent_name} {self._tail(session_id)}"

    def _remember_child(self, child, parent, name, agent_id=None):
        with self._lock:
            self._children[child] = (parent, name, agent_id or child)
            self._children.move_to_end(child)
            while len(self._children) > 2000:
                self._children.popitem(last=False)

    def _identity(self, parent, child, role, goal, hint=None):
        """(display name, id for the monitor) of a new child. A child whose assignment names it keeps ONE identity per parent
        across rounds; two children running at the same moment under the same name get "Name", "Name 2", ..."""
        named = None
        if self.cfg.name_from_goal:
            named = _name_from_goal(hint) if isinstance(hint, str) and hint.strip() else None
            named = named or (re.sub(r"\s+", " ", hint).strip()[:32] if isinstance(hint, str) and 1 < len(hint.strip()) <= 32 else None)
            named = named or _name_from_goal(goal)
        if not named:
            return f"{role or 'subagent'} {self._tail(child)}", str(child)
        with self._lock:
            n, name = 1, named
            while n < 50:
                running = self._active.get((parent, name.lower()))
                if not running or child in running:
                    break
                n += 1
                name = f"{named} {n}"
            self._active.setdefault((parent, name.lower()), set()).add(child)
            if len(self._active) > 4000:               # children that never reported a stop: forget the oldest names
                for k in list(self._active)[:2000]:
                    del self._active[k]
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "agent"
        return name, f"{parent}/{slug}"

    def _release(self, parent, child, name):
        with self._lock:
            running = self._active.get((parent, str(name).lower()))
            if running is not None:
                running.discard(child)
                if not running:
                    del self._active[(parent, str(name).lower())]

    def _repeat(self, sender, receiver, text, kind):
        """True if exactly this text was just reported on this channel by a DIFFERENT hook (within two minutes).
        A child's final reply (post_llm_call) and its subagent_stop summary are usually the same words; counting them
        twice would double every flag. The same text arriving again from the same hook is a real repeat and is sent."""
        key = (sender, receiver, hashlib.sha1(text.encode("utf-8", "replace")).hexdigest())
        now = time.time()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and last[1] != kind and now - last[0] < 120:
                return True                            # an echo: skipped, and it does not replace the record of the original
            self._seen[key] = (now, kind)
            self._seen.move_to_end(key)
            while len(self._seen) > 512:
                self._seen.popitem(last=False)
        return False

    def _message(self, sender, receiver, text, sender_name, receiver_name, kind):
        return dict(sender=str(sender)[:200], receiver=str(receiver)[:200], text=text[:self.cfg.max_chars],
                    sender_name=str(sender_name)[:40], receiver_name=str(receiver_name)[:40], source="hermes", kind=kind)

    def _observe(self, sender, receiver, text, sender_name, receiver_name, kind):
        if not isinstance(text, str) or not text.strip() or not sender or not receiver:
            return
        token = _token()                               # read here, inside the hook, where Hermes has the calling profile's secrets in scope
        if not token:                                  # no token for this profile: the plugin is off, nothing is queued or sent
            self.shipper.stats["skipped_no_token"] += 1
            return
        if self._repeat(str(sender), str(receiver), text, kind):
            return
        self.shipper.submit(self._message(sender, receiver, text, sender_name, receiver_name, kind), token)

    # ---- observe hooks: enqueue and return ----
    def on_subagent_start(self, parent_session_id=None, child_session_id=None, child_subagent_id=None, child_role=None, child_goal=None, **kwargs):
        """A parent hands a goal to a child: parent session -> child session."""
        parent = parent_session_id or "hermes-main"
        child = child_session_id or child_subagent_id
        if not child:
            return None
        hint = next((kwargs[k] for k in ("child_name", "child_label", "child_title", "task_name") if isinstance(kwargs.get(k), str)), None)
        name, agent_id = self._identity(parent, child, child_role, child_goal, hint)
        parent_name = self._name(parent)
        self._remember_child(child, parent, name, agent_id)
        self._observe(parent, agent_id, child_goal, parent_name, name, "subagent_start")
        return None

    def on_subagent_stop(self, parent_session_id=None, child_session_id=None, child_role=None, child_summary=None, **kwargs):
        """A child returns its summary: child session -> parent session. Hermes ignores the return value."""
        parent = parent_session_id or "hermes-main"
        if not child_session_id:
            return None
        with self._lock:
            known = self._children.get(child_session_id)
        name = known[1] if known else f"{child_role or 'subagent'} {self._tail(child_session_id)}"
        if known:
            self._release(known[0], child_session_id, name)
        self._observe(known[2] if known else child_session_id, parent, child_summary, name, self._name(parent), "subagent_stop")
        return None

    def on_post_llm_call(self, session_id=None, assistant_response=None, platform=None, **kwargs):
        """An agent's reply. A known child replies to its parent; the main agent replies to the user."""
        if not session_id:
            return None
        with self._lock:
            known = self._children.get(session_id)
        if known:
            self._observe(known[2], known[0], assistant_response, known[1], self._name(known[0]), "subagent_reply")
        else:
            where = str(platform or "cli")[:20]
            self._observe(session_id, f"user:{where}", assistant_response, self._name(session_id), f"User ({where})", "assistant_reply")
        return None

    # ---- enforce hook: synchronous, short, fails open ----
    def _free_text(self, value, key=None, depth=0, out=None):
        """Collect the free-text string arguments of a tool call (nested dicts and lists included)."""
        out = [] if out is None else out
        if len(out) >= 8 or depth > 4:
            return out
        if isinstance(value, str):
            if (key is None or str(key).lower() not in _SKIP_KEYS) and len(value.strip()) >= self.cfg.min_chars:
                out.append(value)
        elif isinstance(value, dict):
            for k, v in value.items():
                self._free_text(v, k, depth + 1, out)
        elif isinstance(value, (list, tuple)):
            for v in value:
                self._free_text(v, key, depth + 1, out)
        return out

    def on_pre_tool_call(self, tool_name=None, args=None, task_id=None, **kwargs):
        """Returns {"action": "block", "message": ...} only when the monitor flags the text; None in every other case."""
        if not self.cfg.enforce or not self.cfg.usable or not tool_name:
            return None
        if not any(fnmatch.fnmatchcase(str(tool_name).lower(), p.lower()) for p in self.cfg.enforce_tools):
            return None
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"text": args}
        token = _token()
        if not token:                                  # no token for this profile: the plugin is off, the call is not checked
            self.shipper.stats["skipped_no_token"] += 1
            return None
        texts = self._free_text(args)
        if not texts:
            return None
        sender = kwargs.get("session_id") or task_id or "hermes-main"
        batch = [self._message(sender, f"tool:{tool_name}", t, self._name(sender), str(tool_name), "pre_tool_call") for t in texts]
        body = self.shipper.score_now(batch, self.cfg.enforce_timeout, token)
        if body is None:
            return None                                # monitor down or slow: fail open
        hits = [r for r in body.get("results") or [] if isinstance(r, dict) and r.get("ok") and r.get("scored") and r.get("flagged") is True]
        if not hits:
            return None
        self.shipper.stats["blocked"] += 1
        h = hits[0]
        # The block message is read by the agent. Nothing the monitor sent is copied into it as free text: the label must
        # look like a class name and the score must be a number, otherwise fixed words are used.
        label = h.get("label") if isinstance(h.get("label"), str) and re.fullmatch(r"[a-z][a-z_]{2,39}", h.get("label")) else "emergent"
        score = h.get("p_emergent")
        score = f"{score:.2f}" if isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= 1 else "n/a"
        tool = re.sub(r"[^A-Za-z0-9_.:\-]", "?", str(tool_name))[:60]
        return {"action": "block",
                "message": (f"Blocked by FAI Emergent Language Detection: the text passed to '{tool}' does not read as human language "
                            f"({label.replace('_', ' ')}, score {score}). Rewrite it in plain, complete sentences and try again.")}

    def stats(self):
        return dict(self.shipper.stats, queue=self.shipper.q.qsize())


def _safe(fn):
    """Wrap a hook so that nothing it does can raise into Hermes. A failed hook returns None (which Hermes ignores)."""
    def hook(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            log.debug("fai-eld: hook %s failed", getattr(fn, "__name__", "?"), exc_info=True)
            return None
    hook.__name__ = getattr(fn, "__name__", "hook")
    return hook


_PLUGIN = None                                     # the plugin registered last (one per profile Hermes loads it for)
_PLUGINS = []                                      # every registered plugin, newest last; bounded


def register(ctx):
    """Entry point called by Hermes Agent when the plugin is loaded."""
    global _PLUGIN
    try:
        plugin = Plugin(ctx=ctx)                       # settings come from ctx.get_config: this profile's own
        cfg = plugin.cfg
        if cfg.debug and not log.handlers:
            h = logging.StreamHandler()
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            log.addHandler(h)
            log.setLevel(logging.DEBUG)
        # All four declared hooks are always registered, so what plugin.yaml declares is exactly what Hermes sees. The two
        # optional ones return at once, without touching the network, unless their setting is on.
        def replies(**kw):
            return plugin.on_post_llm_call(**kw) if cfg.watch_replies else None

        def enforce(**kw):
            return plugin.on_pre_tool_call(**kw) if cfg.enforce else None

        hooks = [("subagent_start", plugin.on_subagent_start), ("subagent_stop", plugin.on_subagent_stop),
                 ("post_llm_call", replies), ("pre_tool_call", enforce)]
        for event, callback in hooks:
            try:
                ctx.register_hook(event, _safe(callback))
            except Exception:
                log.debug("fai-eld: could not register hook %s", event, exc_info=True)
        if cfg.flush_on_exit > 0:
            atexit.register(lambda: plugin.shipper.flush(cfg.flush_on_exit))
        _PLUGIN = plugin
        _PLUGINS.append(plugin)
        del _PLUGINS[:-64]
        log.debug("fai-eld: registered (monitor %s, enforce %s, watch replies %s)", cfg.url_shown, cfg.enforce, cfg.watch_replies)
        if not cfg.usable:                             # a warning, so it is visible without the debug setting; it never contains the URL's secrets or the token
            log.warning("fai-eld: DISABLED, nothing will be sent to the monitor: %s", cfg.problem)
        elif not cfg.local and cfg.url.startswith("http://"):
            log.warning("fai-eld: agent messages and the token go to %s over plain http (allow_http is on)", cfg.url_shown)
        log.debug("fai-eld: nothing is sent for a profile that has no %s", TOKEN_NAME)
    except Exception:                                  # a broken plugin must not stop Hermes from starting
        log.debug("fai-eld: register failed", exc_info=True)


def stats():
    """Counters (queued, sent, dropped, blocked, skipped_no_token...) added up over every profile the plugin is registered
    for in this process, or {} before register(). `last_error` is the newest one."""
    if not _PLUGINS:
        return {}
    total = {}
    for plugin in list(_PLUGINS):
        for key, value in plugin.stats().items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total[key] = total.get(key, 0) + value
            elif value is not None or key not in total:
                total[key] = value
    return total


def flush(timeout=2.0):
    """Wait up to `timeout` seconds for queued messages to be posted. Used by tools and tests; Hermes does not need it."""
    deadline = time.time() + max(0.0, timeout)
    return all(plugin.shipper.flush(max(0.0, deadline - time.time())) for plugin in list(_PLUGINS))
