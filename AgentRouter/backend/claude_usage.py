#!/usr/bin/env python3
"""Claude Code + Codex usage collector for the KDE "Claude Usage" plasmoid.

Reads Claude Code session transcripts (~/.claude/projects/**/*.jsonl) and
Codex session rollouts (~/.codex/sessions/**/*.jsonl) incrementally, keeps
per-file byte offsets plus running aggregates in one state file per agent,
and emits a compact JSON snapshot on stdout (also written to
~/.cache/claude-widget/snapshot.json).

The snapshot has the combined view of every detected agent at the top level
(now / today / week) and the per-agent views under "providers".

Standard library only.  No network access.

Usage:
    claude_usage.py            # incremental update, print snapshot
    claude_usage.py --rebuild  # drop state and recompute from scratch
    claude_usage.py --pretty   # indent the JSON output
"""

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import time

STATE_VERSION = 3
WORKING_WINDOW = 30          # seconds: recent activity that still counts as "working"
IDLE_AFTER = 300             # seconds without activity -> idle
ACTIVE_GAP_MAX = 300         # gaps longer than this are not counted as active time
SLOT = 10                    # active-time resolution in seconds
SLOTS_PER_DAY = 86400 // SLOT
KEEP_DAYS = 60               # daily aggregates retained
KEEP_IDS_DAYS = 45           # dedupe ids retained
PROMPT_MAX = 140
PARTIAL_GRACE = 10           # seconds before an unterminated last line may be parsed

TOKEN_KEYS = (
    ("input", "input_tokens"),
    ("output", "output_tokens"),
    ("cache_read", "cache_read_input_tokens"),
    ("cache_write", "cache_creation_input_tokens"),
)

NON_PROMPT_PREFIXES = (
    "<command-", "<local-command", "<task-notification", "<system-reminder",
    "[Request interrupted", "Caveat:",
)


def home_dir():
    return os.path.expanduser("~")


def default_projects_dir():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home_dir(), ".claude")
    return os.path.join(base, "projects")


def default_codex_dir():
    base = os.environ.get("CODEX_HOME") or os.path.join(home_dir(), ".codex")
    return os.path.join(base, "sessions")


def default_cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(home_dir(), ".cache")
    return os.path.join(base, "claude-widget")


# ---------------------------------------------------------------- helpers

def parse_ts(value):
    """ISO-8601 timestamp -> epoch seconds (float) or None."""
    if not isinstance(value, str) or not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def local_dt(epoch):
    # System local timezone (America/Tijuana on this machine; honours $TZ).
    return dt.datetime.fromtimestamp(epoch)


def day_key(epoch):
    return local_dt(epoch).strftime("%Y-%m-%d")


def day_start_epoch(epoch):
    d = local_dt(epoch)
    return dt.datetime(d.year, d.month, d.day).timestamp()


def project_name(cwd):
    if not isinstance(cwd, str) or not cwd:
        return "unknown"
    p = cwd.rstrip("/")
    if p == home_dir().rstrip("/"):
        return "~"
    return os.path.basename(p) or p


def short_path(p):
    if not isinstance(p, str) or not p:
        return ""
    return os.path.basename(p.rstrip("/")) or p


def clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def describe_tool(name, inp):
    """Human readable description of a tool call."""
    inp = inp if isinstance(inp, dict) else {}
    fp = short_path(inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or "")
    n = name or "tool"
    if n in ("Edit", "MultiEdit", "NotebookEdit"):
        return "Editing " + fp if fp else "Editing a file"
    if n == "Write":
        return "Writing " + fp if fp else "Writing a file"
    if n == "Read":
        return "Reading " + fp if fp else "Reading a file"
    if n == "Bash":
        desc = inp.get("description")
        return clip("Running: " + desc, 60) if isinstance(desc, str) and desc else "Running command"
    if n in ("Grep", "Glob"):
        return "Searching files"
    if n == "WebFetch":
        return "Fetching a web page"
    if n == "WebSearch":
        return "Searching the web"
    if n in ("Task", "Agent"):
        return "Delegating to a subagent"
    if n == "TodoWrite":
        return "Updating todo list"
    if n.startswith("mcp__"):
        parts = n.split("__")
        return "Using " + (parts[-1] if parts[-1] else n)
    return "Using " + n


def tool_detail(name, inp, cwd):
    """Secondary line for a tool call: the file path relative to the project (if any)."""
    inp = inp if isinstance(inp, dict) else {}
    fp = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
    if not isinstance(fp, str) or not fp or name not in (
            "Edit", "MultiEdit", "NotebookEdit", "Write", "Read", "Grep", "Glob"):
        return ""
    if isinstance(cwd, str) and cwd and os.path.isabs(fp):
        base = cwd.rstrip("/") + "/"
        if fp.startswith(base):
            fp = fp[len(base):]
        else:
            home = home_dir().rstrip("/") + "/"
            if fp.startswith(home):
                fp = "~/" + fp[len(home):]
    return clip(fp, 120)


def new_day():
    return {
        "tokens": {k: 0 for k, _ in TOKEN_KEYS},
        "hourly": {k: [0] * 24 for k, _ in TOKEN_KEYS},
        "tool_calls": 0,
        "messages": 0,
        "sessions": [],
        "projects": {},
        "models": {},
        "active_bits": "",   # hex bitmap of SLOT-second slots
        "prompts": 0,
    }


def empty_state():
    return {
        "version": STATE_VERSION,
        "files": {},       # path -> {offset, ino, size}
        "seen": {},        # message id / tool_use id -> day ordinal
        "days": {},        # YYYY-MM-DD -> day aggregate
        "sessions": {},    # sessionId -> live info
        "stats": {"malformed": 0, "lines": 0},
    }


# ---------------------------------------------------------------- bitmap

def bits_set_range(day, start_slot, end_slot):
    """Mark [start_slot, end_slot] (inclusive) as active in a day's bitmap."""
    nbytes = SLOTS_PER_DAY // 8
    raw = bytearray.fromhex(day["active_bits"]) if day["active_bits"] else bytearray(nbytes)
    if len(raw) != nbytes:
        raw = bytearray(nbytes)
    start_slot = max(0, start_slot)
    end_slot = min(SLOTS_PER_DAY - 1, end_slot)
    for s in range(start_slot, end_slot + 1):
        raw[s >> 3] |= 1 << (s & 7)
    day["active_bits"] = raw.hex()


def bits_count(day):
    if not day.get("active_bits"):
        return 0
    return sum(bin(b).count("1") for b in bytes.fromhex(day["active_bits"]))


# ---------------------------------------------------------------- collector

class Collector:
    def __init__(self, state, now):
        self.state = state
        self.now = now

    def day(self, key):
        days = self.state["days"]
        if key not in days:
            days[key] = new_day()
        return days[key]

    def session(self, sid):
        ss = self.state["sessions"]
        if sid not in ss:
            ss[sid] = {
                "last_ts": 0, "kind": None, "action": "", "detail": "", "prompt": "",
                "prompt_ts": 0, "project": "", "model": "", "stop": None,
            }
        return ss[sid]

    def mark_active(self, sess, ts):
        """Active time: union of gaps between consecutive events <= ACTIVE_GAP_MAX."""
        prev = sess.get("act_ts") or 0
        if ts <= prev:
            return
        sess["act_ts"] = ts
        if prev <= 0 or ts - prev > ACTIVE_GAP_MAX:
            return
        a = prev
        while a < ts:  # split across local midnight
            d0 = day_start_epoch(a)
            d1 = d0 + 86400
            seg_end = min(ts, d1 - 1e-6)
            key = day_key(a)
            # half-open slot range for [a, seg_end)
            s0 = int((a - d0) // SLOT)
            s1 = int((seg_end - d0 - 1e-6) // SLOT)
            if s1 >= s0:
                bits_set_range(self.day(key), s0, s1)
            a = d1 if ts >= d1 else ts

    def wanted(self, line):
        """Cheap prefilter on the raw line: only assistant/user records matter."""
        return b'"assistant"' in line or b'"user"' in line

    def feed(self, obj, path=None):
        if not isinstance(obj, dict):
            return
        t = obj.get("type")
        if t == "assistant":
            self.assistant(obj)
        elif t == "user":
            self.user(obj)

    def assistant(self, obj):
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return
        ts = parse_ts(obj.get("timestamp"))
        if ts is None:
            return
        sid = obj.get("sessionId") or "?"
        key = day_key(ts)
        ordinal = int(ts // 86400)
        seen = self.state["seen"]
        mid = msg.get("id")
        model = msg.get("model") or ""
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        project = project_name(obj.get("cwd"))
        day = None

        if mid and mid not in seen:
            seen[mid] = ordinal
            day = self.day(key)
            hour = local_dt(ts).hour
            total = 0
            for short, field in TOKEN_KEYS:
                v = usage.get(field)
                v = int(v) if isinstance(v, (int, float)) and v > 0 else 0
                day["tokens"][short] += v
                day["hourly"][short][hour] += v
                total += v
            day["messages"] += 1
            if total:
                day["projects"][project] = day["projects"].get(project, 0) + total
            if model and not model.startswith("<"):
                day["models"][model] = day["models"].get(model, 0) + 1
            if sid not in day["sessions"]:
                day["sessions"].append(sid)

        content = msg.get("content")
        last_block = None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                last_block = block
                if block.get("type") == "tool_use":
                    tid = block.get("id") or (str(mid) + ":" + str(block.get("name")))
                    if tid not in seen:
                        seen[tid] = ordinal
                        self.day(key)["tool_calls"] += 1

        sess = self.session(sid)
        self.mark_active(sess, ts)
        if ts >= sess["last_ts"]:
            sess["last_ts"] = ts
            sess["project"] = project
            if model and not model.startswith("<"):
                sess["model"] = model
            sess["stop"] = msg.get("stop_reason")
            btype = last_block.get("type") if last_block else None
            if btype == "tool_use":
                sess["kind"] = "tool_use"
                sess["action"] = describe_tool(last_block.get("name"), last_block.get("input"))
                sess["detail"] = tool_detail(last_block.get("name"), last_block.get("input"), obj.get("cwd"))
            elif btype == "thinking" or btype == "redacted_thinking":
                sess["kind"] = "assistant"
                sess["action"] = "Thinking"
                sess["detail"] = ""
            else:
                sess["kind"] = "assistant"
                sess["action"] = "Writing a reply"
                sess["detail"] = ""

    def user(self, obj):
        ts = parse_ts(obj.get("timestamp"))
        if ts is None:
            return
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return
        content = msg.get("content")
        text = None
        has_result = False
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and text is None:
                    text = item.get("text")
                elif item.get("type") == "tool_result":
                    has_result = True
        sid = obj.get("sessionId") or "?"
        sess = self.session(sid)
        self.mark_active(sess, ts)
        is_prompt = (
            isinstance(text, str) and text.strip()
            and not obj.get("isMeta")
            and not text.lstrip().startswith(NON_PROMPT_PREFIXES)
        )
        interrupted = isinstance(text, str) and text.lstrip().startswith("[Request interrupted")
        if is_prompt and not obj.get("isSidechain"):
            self.day(day_key(ts))["prompts"] += 1
            if ts >= sess.get("prompt_ts", 0):
                sess["prompt"] = clip(text, PROMPT_MAX)
                sess["prompt_ts"] = ts
        if obj.get("cwd"):
            sess["project"] = project_name(obj.get("cwd"))
        if ts >= sess["last_ts"]:
            sess["last_ts"] = ts
            sess["detail"] = ""
            if interrupted:
                sess["kind"] = "interrupted"
                sess["action"] = "Interrupted"
            elif is_prompt:
                sess["kind"] = "prompt"
                sess["action"] = "Reading your prompt"
            elif has_result:
                sess["kind"] = "tool_result"
                sess["action"] = "Thinking"


# ---------------------------------------------------------------- codex collector

CODEX_MARKERS = (
    b'"session_meta"', b'"turn_context"', b'"token_usage_record"', b'"task_started"',
    b'"task_complete"', b'"turn_aborted"', b'"item_completed"', b'"token_count"',
    b'"function_call"', b'"custom_tool_call"', b'"reasoning"',
)
CODEX_TOOL_ITEMS = ("CommandExecution", "FileChange", "McpToolCall", "DynamicToolCall",
                    "Extension", "ImageView", "WebSearch")


def strip_file_url(p):
    if isinstance(p, str) and p.startswith("file://"):
        return p[len("file://"):]
    return p


def rel_to(fp, cwd):
    fp = strip_file_url(fp)
    if not isinstance(fp, str) or not fp:
        return ""
    cwd = strip_file_url(cwd)
    if isinstance(cwd, str) and cwd and os.path.isabs(fp):
        base = cwd.rstrip("/") + "/"
        if fp.startswith(base):
            return clip(fp[len(base):], 120)
        home = home_dir().rstrip("/") + "/"
        if fp.startswith(home):
            return clip("~/" + fp[len(home):], 120)
    return clip(fp, 120)


def codex_command_text(cmd):
    """["/bin/bash", "-lc", "ls -la"] -> "ls -la"."""
    if isinstance(cmd, list):
        parts = [str(c) for c in cmd]
        if len(parts) >= 3 and parts[1] in ("-lc", "-c"):
            return parts[2]
        return " ".join(parts)
    return str(cmd or "")


def describe_codex_item(item, cwd):
    """(action, detail) for a completed Codex item, or None to ignore it."""
    t = item.get("type")
    if t == "CommandExecution":
        parsed = item.get("parsed_cmd") if isinstance(item.get("parsed_cmd"), list) else []
        first = parsed[0] if parsed and isinstance(parsed[0], dict) else {}
        kind = first.get("type")
        if kind == "read" and first.get("name"):
            return "Reading " + short_path(first.get("name")), rel_to(first.get("path"), cwd)
        if kind in ("search", "list_files"):
            return "Searching files", ""
        # commands are not exposed as detail (they may contain secrets)
        return "Running command", ""
    if t == "FileChange":
        changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
        paths = list(changes)
        if not paths:
            return "Editing files", ""
        first = paths[0]
        label = "Editing " + short_path(strip_file_url(first))
        if len(paths) > 1:
            label += " +%d" % (len(paths) - 1)
        return label, rel_to(first, cwd)
    if t == "McpToolCall":
        return "Using " + str(item.get("tool") or item.get("server") or "a tool"), ""
    if t == "DynamicToolCall":
        return "Using " + str(item.get("tool") or "a tool"), ""
    if t in ("Extension", "WebSearch"):
        kind = str(item.get("kind") or "")
        if "search" in kind or t == "WebSearch":
            return "Searching the web", ""
        return "Using " + (kind or "an extension"), ""
    if t == "ImageView":
        return "Viewing " + short_path(strip_file_url(item.get("path") or "")) if item.get("path") else "Viewing an image", ""
    if t == "Reasoning":
        return "Thinking", ""
    if t == "AgentMessage":
        return "Writing a reply", ""
    return None


def describe_codex_call(name, args):
    n = str(name or "")
    if n in ("exec", "exec_command", "shell", "local_shell", "container.exec", "unified_exec"):
        return "Running command"
    if n == "apply_patch":
        return "Editing files"
    if n == "wait":
        return "Waiting on a command"
    if n in ("request_user_input", "request_user_input_async"):
        return "Asking you a question"
    if n in ("web_search", "web.run"):
        return "Searching the web"
    if n == "update_plan":
        return "Updating plan"
    return "Using " + n if n else "Using a tool"


class CodexCollector(Collector):
    """Codex rollout files: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl.

    One file is one session.  Tokens come from token_usage_record (one per
    model response, deduped by response id); older rollouts without those
    records fall back to the last_token_usage of token_count events.  Codex
    input_tokens include cached tokens, so cached ones are moved to cache_read.
    """

    def wanted(self, line):
        head = line[:400]
        return any(m in head for m in CODEX_MARKERS)

    def sid_for(self, path):
        base = os.path.basename(path or "?")
        return base[:-6] if base.endswith(".jsonl") else base

    def feed(self, obj, path=None):
        if not isinstance(obj, dict):
            return
        ts = parse_ts(obj.get("timestamp"))
        if ts is None:
            return
        p = obj.get("payload")
        if not isinstance(p, dict):
            return
        sid = self.sid_for(path)
        sess = self.session(sid)
        t = obj.get("type")
        pt = p.get("type")

        if t == "session_meta":
            if p.get("cwd"):
                sess["cwd"] = p.get("cwd")
                sess["project"] = project_name(p.get("cwd"))
            return
        if t == "turn_context":
            if p.get("cwd"):
                sess["cwd"] = p.get("cwd")
                sess["project"] = project_name(p.get("cwd"))
            if p.get("model"):
                sess["model"] = p.get("model")
            return
        if t == "token_usage_record":
            sess["has_tur"] = True
            rid = p.get("response_id") or ("%s:%s" % (sid, obj.get("timestamp")))
            self.add_usage(sess, sid, ts, "r:" + str(rid), p.get("usage"))
            return
        if t == "event_msg" and pt == "token_count":
            self.limits(ts, p.get("rate_limits"))
            info = p.get("info") if isinstance(p.get("info"), dict) else {}
            if not sess.get("has_tur") and info.get("last_token_usage"):
                tot = info.get("total_token_usage") or {}
                key = "c:%s:%s" % (sid, tot.get("total_tokens"))
                self.add_usage(sess, sid, ts, key, info.get("last_token_usage"))
            return

        self.mark_active(sess, ts)
        newest = ts >= sess["last_ts"]
        key = day_key(ts)
        ordinal = int(ts // 86400)

        if t == "event_msg" and pt == "task_started":
            if newest:
                sess.update(last_ts=ts, kind="prompt", action="Thinking", detail="",
                            turn_open=True, stop=None)
        elif t == "event_msg" and pt == "task_complete":
            if newest:
                sess.update(last_ts=ts, kind="assistant", action="Finished", detail="",
                            turn_open=False, stop="end_turn")
        elif t == "event_msg" and pt == "turn_aborted":
            if newest:
                sess.update(last_ts=ts, kind="interrupted", action="Interrupted", detail="",
                            turn_open=False, stop="end_turn")
        elif t == "event_msg" and pt == "item_completed":
            item = p.get("item") if isinstance(p.get("item"), dict) else {}
            it = item.get("type")
            if it == "UserMessage":
                text = ""
                for c in item.get("content") or []:
                    if isinstance(c, dict) and c.get("type") in ("text", "Text") and c.get("text"):
                        text = c.get("text")
                        break
                if text.strip():
                    mid = "u:" + str(item.get("id") or "%s:%s" % (sid, obj.get("timestamp")))
                    if mid not in self.state["seen"]:
                        self.state["seen"][mid] = ordinal
                        self.day(key)["prompts"] += 1
                    if ts >= sess.get("prompt_ts", 0):
                        sess["prompt"] = clip(text, PROMPT_MAX)
                        sess["prompt_ts"] = ts
                    if newest:
                        sess.update(last_ts=ts, kind="prompt", action="Reading your prompt", detail="")
                return
            if it in CODEX_TOOL_ITEMS:
                tid = "t:" + str(item.get("id") or "%s:%s" % (sid, obj.get("timestamp")))
                if tid not in self.state["seen"]:
                    self.state["seen"][tid] = ordinal
                    self.day(key)["tool_calls"] += 1
            desc = describe_codex_item(item, sess.get("cwd"))
            if desc and newest:
                kind = "assistant" if it in ("AgentMessage",) else "tool_result"
                sess.update(last_ts=ts, kind=kind, action=desc[0], detail=desc[1])
        elif t == "response_item" and pt in ("function_call", "custom_tool_call"):
            if newest:
                sess.update(last_ts=ts, kind="tool_use",
                            action=describe_codex_call(p.get("name"), p.get("arguments")), detail="")
        elif t == "response_item" and pt == "reasoning":
            if newest:
                sess.update(last_ts=ts, kind="assistant", action="Thinking", detail="")

        if sid not in self.day(key)["sessions"]:
            self.day(key)["sessions"].append(sid)

    def add_usage(self, sess, sid, ts, uid, usage):
        if not isinstance(usage, dict):
            return
        seen = self.state["seen"]
        if uid in seen:
            return
        seen[uid] = int(ts // 86400)

        def num(k):
            v = usage.get(k)
            return int(v) if isinstance(v, (int, float)) and v > 0 else 0

        cached = num("cached_input_tokens")
        vals = {
            "input": max(0, num("input_tokens") - cached),
            "output": num("output_tokens"),
            "cache_read": cached,
            "cache_write": num("cache_write_input_tokens"),
        }
        key = day_key(ts)
        day = self.day(key)
        hour = local_dt(ts).hour
        total = 0
        for k, v in vals.items():
            day["tokens"][k] += v
            day["hourly"][k][hour] += v
            total += v
        day["messages"] += 1
        project = sess.get("project") or "unknown"
        if total:
            day["projects"][project] = day["projects"].get(project, 0) + total
        model = sess.get("model") or ""
        if model:
            day["models"][model] = day["models"].get(model, 0) + 1
        if sid not in day["sessions"]:
            day["sessions"].append(sid)

    def limits(self, ts, rl):
        if not isinstance(rl, dict):
            return
        cur = self.state.get("limits") or {}
        if ts < cur.get("ts", 0):
            return
        out = {"ts": ts, "plan": rl.get("plan_type") or ""}
        for name in ("primary", "secondary"):
            w = rl.get(name)
            if isinstance(w, dict) and isinstance(w.get("used_percent"), (int, float)):
                out[name] = {
                    "used_percent": float(w.get("used_percent")),
                    "window_minutes": w.get("window_minutes"),
                    "resets_at": w.get("resets_at"),
                }
        self.state["limits"] = out


# ---------------------------------------------------------------- file scanning

def iter_transcripts(root):
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f.endswith(".jsonl"):
                yield os.path.join(dirpath, f)


def scan(state, collector, root, now):
    files = state["files"]
    present = set()
    stats = state["stats"]
    for path in iter_transcripts(root):
        try:
            st = os.stat(path)
        except OSError:
            continue
        present.add(path)
        rec = files.get(path)
        if rec is None or rec.get("ino") != st.st_ino or st.st_size < rec.get("offset", 0):
            # new, replaced/rotated, or truncated file: start over (dedupe ids
            # prevent double counting of already-seen messages)
            rec = {"offset": 0, "ino": st.st_ino}
            files[path] = rec
        if st.st_size == rec["offset"]:
            continue
        try:
            with open(path, "rb") as fh:
                fh.seek(rec["offset"])
                data = fh.read()
        except OSError:
            continue
        end = data.rfind(b"\n") + 1
        complete, tail = data[:end], data[end:]
        consumed = end
        if tail.strip() and now - st.st_mtime > PARTIAL_GRACE:
            # unterminated final line in a quiet file: accept it if valid JSON
            try:
                json.loads(tail)
                complete += tail + b"\n"
                consumed += len(tail)
            except ValueError:
                pass
        for line in complete.split(b"\n"):
            if not line.strip():
                continue
            stats["lines"] = stats.get("lines", 0) + 1
            if not collector.wanted(line):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                stats["malformed"] = stats.get("malformed", 0) + 1
                continue
            collector.feed(obj, path)
        rec["offset"] += consumed
        rec["size"] = st.st_size
    for gone in [p for p in files if p not in present]:
        del files[gone]   # deleted file: forget offset, keep aggregates


def prune(state, now):
    cutoff_day = (local_dt(now) - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    for k in [k for k in state["days"] if k < cutoff_day]:
        del state["days"][k]
    min_ord = int(now // 86400) - KEEP_IDS_DAYS
    seen = state["seen"]
    for k in [k for k, v in seen.items() if v < min_ord]:
        del seen[k]
    for sid in [s for s, v in state["sessions"].items() if now - v.get("last_ts", 0) > 3 * 86400]:
        del state["sessions"][sid]


# ---------------------------------------------------------------- snapshot

def tokens_total(t):
    return sum(t.get(k, 0) for k, _ in TOKEN_KEYS)


def build_snapshot(state, now, meta):
    sessions = state["sessions"]
    latest_sid, latest = None, None
    for sid, s in sessions.items():
        if latest is None or s.get("last_ts", 0) > latest.get("last_ts", 0):
            latest_sid, latest = sid, s
    active_sessions = sum(1 for s in sessions.values() if now - s.get("last_ts", 0) <= IDLE_AFTER)

    status, action, detail, age = "idle", "", "", None
    if latest and latest.get("last_ts"):
        age = max(0.0, now - latest["last_ts"])
        kind = latest.get("kind")
        if age > IDLE_AFTER:
            status = "idle"
        elif age <= WORKING_WINDOW and kind in ("tool_use", "tool_result", "prompt") or (
            age <= WORKING_WINDOW and kind == "assistant" and latest.get("stop") not in ("end_turn", "stop_sequence", "max_tokens", "refusal")
        ):
            status = "working"
        else:
            status = "waiting"
        if status == "working":
            action = latest.get("action") or "Working"
            detail = latest.get("detail") or ""
        elif status == "waiting":
            action = "Waiting for you"
        else:
            action = "Idle"

    today_key = day_key(now)
    today = state["days"].get(today_key) or new_day()
    active_min = round(bits_count(today) * SLOT / 60.0, 1)

    week = []
    wk_tokens = {k: 0 for k, _ in TOKEN_KEYS}
    wk_projects = {}
    wk_sessions = set()
    wk_tools = 0
    wk_messages = 0
    wk_active = 0.0
    base = local_dt(now)
    for i in range(6, -1, -1):
        d = base - dt.timedelta(days=i)
        key = d.strftime("%Y-%m-%d")
        rec = state["days"].get(key) or new_day()
        for k in wk_tokens:
            wk_tokens[k] += rec["tokens"][k]
        for p, v in rec["projects"].items():
            wk_projects[p] = wk_projects.get(p, 0) + v
        wk_sessions.update(rec["sessions"])
        wk_tools += rec["tool_calls"]
        wk_messages += rec["messages"]
        day_active = round(bits_count(rec) * SLOT / 60.0, 1)
        wk_active += day_active
        week.append({
            "date": key,
            "label": d.strftime("%a"),
            "today": i == 0,
            "input": rec["tokens"]["input"],
            "output": rec["tokens"]["output"],
            "cache_read": rec["tokens"]["cache_read"],
            "cache_write": rec["tokens"]["cache_write"],
            "total": tokens_total(rec["tokens"]),
            "sessions": len(rec["sessions"]),
            "tool_calls": rec["tool_calls"],
            "messages": rec["messages"],
            "active_minutes": day_active,
        })
    top = sorted(wk_projects.items(), key=lambda kv: kv[1], reverse=True)[:5]

    hourly = []
    for h in range(24):
        row = {"hour": h}
        tot = 0
        for k, _ in TOKEN_KEYS:
            row[k] = today["hourly"][k][h]
            tot += row[k]
        row["total"] = tot
        hourly.append(row)

    model = (latest or {}).get("model") or ""
    return {
        "ok": True,
        "generated_at": dt.datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "now": {
            "status": status,
            "action": action,
            "detail": detail,
            "seconds_since_activity": None if age is None else round(age, 1),
            "latest_prompt": (latest or {}).get("prompt", ""),
            "project": (latest or {}).get("project", ""),
            "model": model,
            "model_short": model.replace("claude-", "") if model else "",
            "session_id": latest_sid or "",
            "active_sessions": active_sessions,
        },
        "today": {
            "date": today_key,
            "tokens": dict(today["tokens"], total=tokens_total(today["tokens"])),
            "sessions": len(today["sessions"]),
            "messages": today["messages"],
            "prompts": today.get("prompts", 0),
            "tool_calls": today["tool_calls"],
            "active_minutes": active_min,
            "hourly": hourly,
        },
        "week": {
            "days": week,
            "tokens": dict(wk_tokens, total=tokens_total(wk_tokens)),
            "sessions": len(wk_sessions),
            "tool_calls": wk_tools,
            "messages": wk_messages,
            "active_minutes": round(wk_active, 1),
            "top_projects": [{"name": n, "tokens": v} for n, v in top],
        },
        "meta": meta,
    }


def public_limit(state, now):
    r = state.get("limits") or {}
    ts = r.get("ts", 0)
    if not isinstance(ts, (int, float)) or ts > now + 60 or now - ts > 900:
        return {"available": False, "reason": "No recent quota reading"}
    windows = {}
    for key in ("primary", "secondary"):
        w = r.get(key) or {}
        u, reset = w.get("used_percent"), w.get("resets_at")
        if isinstance(u, (int, float)) and 0 <= u <= 100 and isinstance(reset, (int, float)) and reset > now:
            windows[key] = {"used_percent": u, "remaining_percent": round(100-u, 1),
                            "resets_at": reset, "window_minutes": w.get("window_minutes")}
    if not windows:
        return {"available": False, "reason": "Quota window expired or missing"}
    return {"available": True, "observed_at": ts, "windows": windows,
            "used_percent": max(w["used_percent"] for w in windows.values())}


def recommend(providers):
    present = [n for n in ("claude", "codex") if providers[n].get("installed", providers[n]["detected"])]
    if not present:
        return {"provider": None, "reason": "Neither CLI has local sessions", "confidence": "unavailable"}
    if len(present) == 1:
        return {"provider": present[0], "reason": "Only detected CLI", "confidence": "availability-only"}
    missing = [n for n in present if not providers[n]["limit"].get("available")]
    if missing:
        return {"provider": None, "reason": "Fresh quota unavailable for " + ", ".join(missing),
                "confidence": "unavailable"}
    choice = min(present, key=lambda n: (providers[n]["limit"]["used_percent"], n))
    return {"provider": choice, "reason": "More headroom in tightest observed quota window",
            "confidence": "manual" if any(providers[n]["limit"].get("source") == "manual" for n in present) else "observed"}


# ---------------------------------------------------------------- persistence

def atomic_write(path, text, mode=0o600):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st, dict) and st.get("version") == STATE_VERSION:
            for k, v in empty_state().items():
                st.setdefault(k, v)
            return st
    except (OSError, ValueError):
        pass
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rebuild", action="store_true", help="drop saved state and recompute")
    ap.add_argument("--pretty", action="store_true", help="indent JSON output")
    ap.add_argument("--projects-dir", default=default_projects_dir())
    ap.add_argument("--codex-dir", default=default_codex_dir())
    ap.add_argument("--cache-dir", default=default_cache_dir())
    ap.add_argument("--no-write", action="store_true", help="do not write snapshot.json")
    args = ap.parse_args(argv)

    os.makedirs(args.cache_dir, exist_ok=True)
    # serialise concurrent runs (e.g. widget timer + manual run)
    lock_fh = open(os.path.join(args.cache_dir, ".lock"), "a")
    try:
        import fcntl
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
    except (ImportError, OSError):
        pass

    t0 = time.time()
    now = t0
    state_path = os.path.join(args.cache_dir, "state.json")
    codex_path = os.path.join(args.cache_dir, "codex-state.json")
    snap_path = os.path.join(args.cache_dir, "snapshot.json")
    state = None if args.rebuild else load_state(state_path)
    rebuilt = state is None
    if state is None:
        state = empty_state()

    collector = Collector(state, now)
    if os.path.isdir(args.projects_dir):
        scan(state, collector, args.projects_dir, now)
    prune(state, now)
    cs = None if args.rebuild else load_state(codex_path)
    codex_rebuilt = cs is None
    cs = cs or empty_state()
    if os.path.isdir(args.codex_dir):
        scan(cs, CodexCollector(cs, now), args.codex_dir, now)
    prune(cs, now)

    meta = {
        "files": len(state["files"]),
        "lines_total": state["stats"].get("lines", 0),
        "malformed_lines": state["stats"].get("malformed", 0),
        "rebuilt": rebuilt,
        "elapsed_ms": 0,
        "projects_dir_found": os.path.isdir(args.projects_dir),
    }
    claude = build_snapshot(state, now, meta)
    cm = {"files": len(cs["files"]), "rebuilt": codex_rebuilt,
          "malformed_lines": cs["stats"].get("malformed", 0)}
    codex = build_snapshot(cs, now, cm)
    providers = {
        "claude": dict(detected=bool(shutil.which("claude") or state["files"]), installed=bool(shutil.which("claude")), has_history=bool(state["files"]), now=claude["now"], today=claude["today"],
                       week=claude["week"], limit={"available": False, "reason": "Quota not in transcripts"}),
        "codex": dict(detected=bool(shutil.which("codex") or cs["files"]), installed=bool(shutil.which("codex")), has_history=bool(cs["files"]), now=codex["now"], today=codex["today"],
                      week=codex["week"], limit=public_limit(cs, now)),
    }
    present = [n for n in ("claude", "codex") if providers[n]["detected"]]
    latest = min(present, key=lambda n: providers[n]["now"].get("seconds_since_activity") if
                 providers[n]["now"].get("seconds_since_activity") is not None else float("inf")) if present else None
    now_view = dict(providers[latest]["now"], provider=latest) if latest else dict(claude["now"], provider="")
    snap = dict(ok=True, generated_at=claude["generated_at"], providers=providers, detected=present,
                recommendation=recommend(providers), now=now_view, today=claude["today"],
                week=claude["week"], meta=meta)
    try:
        atomic_write(state_path, json.dumps(state, separators=(",", ":")))
        atomic_write(codex_path, json.dumps(cs, separators=(",", ":")))
    except OSError as exc:
        meta["state_error"] = str(exc)
    meta["elapsed_ms"] = int((time.time() - t0) * 1000)
    out = json.dumps(snap, indent=2 if args.pretty else None, separators=None if args.pretty else (",", ":"))
    if not args.no_write:
        try:
            atomic_write(snap_path, out)
        except OSError as exc:
            meta["snapshot_error"] = str(exc)
    sys.stdout.write(out + "\n")
    lock_fh.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # never leave the widget without JSON
        sys.stdout.write(json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}) + "\n")
        sys.exit(1)
