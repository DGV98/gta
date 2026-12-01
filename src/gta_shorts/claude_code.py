"""Claude Code in headless mode (``claude -p``): the Claude subscription, no API key.

Shared by ``gta-shorts rank`` (Claude scores the to_post folder) and the Claude
bridge (Claude picks the moments instead of Gemini). Each call is one
``claude -p`` run: a fixed system prompt, the prompt on stdin, the answer as
JSON. With a JSON schema, Claude Code checks the answer against it.

Failures raise :class:`ClaudeError` with a ``kind``:
  "limit"    the plan's usage limit (``resets_at`` when the message says when)
  "auth"     not logged in, or the login/token expired or was revoked
  "timeout"  no answer in time
  "failed"   anything else (the CLI crashed, an API error, an unusable answer)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

INSTALL = ("install Claude Code in Ubuntu: curl -fsSL https://claude.ai/install.sh | bash, "
           "then run `claude` once and log in with your Claude account")

_LIMIT = re.compile(
    r"usage limit|rate.?limit|hit your (?:\w+ )?limit|limit (?:reached|hit|exceeded)"
    r"|limit will reset|out of (?:extra )?usage|(?:session|weekly|daily|5-hour|opus|sonnet) limit",
    re.I)
_AUTH = re.compile(r"log ?in\b|logged out|api key|oauth|authenticat|unauthori[sz]ed|credential"
                   r"|token (?:has )?expired|revoked", re.I)
_EPOCH = re.compile(r"\|(\d{10})\b")
_RESETS = re.compile(
    r"resets?\s+(?:at\s+)?(?:(mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+|UTC)\))?", re.I)
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class ClaudeError(RuntimeError):
    def __init__(self, message: str, kind: str = "failed",
                 resets_at: Optional[datetime] = None):
        super().__init__(message)
        self.kind = kind
        self.resets_at = resets_at


@dataclass
class Answer:
    data: Any                  # the JSON answer (checked against the schema when one was given)
    text: str                  # Claude's final text
    model: str                 # the model that answered
    input_tokens: int
    output_tokens: int
    seconds: float


def find_claude() -> Optional[str]:
    """The Linux ``claude``; never a Windows one that WSL puts on PATH from /mnt/c."""
    for p in (Path.home() / ".local/bin/claude", Path.home() / ".claude/local/claude"):
        if p.exists():
            return str(p)
    found = shutil.which("claude")
    return found if found and not found.startswith("/mnt/") else None


def classify(message: str, status: Optional[int] = None) -> str:
    """"limit", "auth" or "failed" for an error message from Claude Code."""
    if status == 429 or _LIMIT.search(message):
        return "limit"
    if status in (401, 403) or _AUTH.search(message):
        return "auth"
    return "failed"


def parse_reset(message: str, now: datetime) -> Optional[datetime]:
    """When a usage-limit message says the limit resets (UTC), or None.

    Understands "...|1764432000" (a Unix time) and "resets 3pm", "resets at
    10:30am (America/Chicago)", "resets Mon 9am". A time without a zone is the
    machine's local time, which is how Claude Code prints it."""
    m = _EPOCH.search(message)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), timezone.utc)
    m = _RESETS.search(message)
    if not m:
        return None
    day, hour, minute, ampm, zone = m.groups()
    hour, minute = int(hour), int(minute or 0)
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    try:
        tz = ZoneInfo(zone) if zone else now.astimezone().tzinfo
    except (ZoneInfoNotFoundError, ValueError):
        tz = now.astimezone().tzinfo
    local = now.astimezone(tz)
    at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day:
        at += timedelta(days=(_DAYS.index(day.lower()[:3]) - at.weekday()) % 7)
        if at <= local:
            at += timedelta(days=7)
    elif at <= local:
        at += timedelta(days=1)
    return at.astimezone(timezone.utc)


def parse_json_text(text: str) -> Any:
    """The JSON object in ``text`` (code fences and chatter around it allowed), or None."""
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s)
    for candidate in (s, s[s.find("{"):s.rfind("}") + 1] if "{" in s else ""):
        if candidate:
            try:
                return json.loads(candidate)
            except ValueError:
                pass
    return None


def command(claude: str, *, model: str, system: str, schema: Optional[dict] = None,
            tools: Sequence[str] = ()) -> List[str]:
    """The ``claude -p`` command line. ``tools``: the only ones Claude may use (none by default)."""
    cmd = [claude, "-p", "--model", model, "--system-prompt", system, "--tools", ",".join(tools)]
    if tools:
        cmd += ["--allowedTools", ",".join(tools), "--permission-mode", "dontAsk"]
    cmd += ["--no-session-persistence", "--output-format", "json"]
    if schema is not None:
        cmd += ["--json-schema", json.dumps(schema)]
    return cmd


def run(prompt: str, *, claude: str, model: str, system: str, schema: Optional[dict] = None,
        tools: Sequence[str] = (), cwd: Optional[Path] = None, timeout: float = 900,
        runner=subprocess.run, clock=lambda: datetime.now(timezone.utc)) -> Answer:
    """One ``claude -p`` run. Raises ClaudeError."""
    cmd = command(claude, model=model, system=system, schema=schema, tools=tools)
    t0 = time.monotonic()
    try:
        r = runner(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                   cwd=str(cwd) if cwd else None, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ClaudeError(f"Claude took longer than {timeout / 60:.0f} min", "timeout") from None
    except OSError as e:
        raise ClaudeError(f"claude failed: {e}") from None
    try:
        out = json.loads(r.stdout or "")
    except ValueError:
        out = None
    if not isinstance(out, dict):
        msg = (r.stderr or r.stdout or "").strip()[-400:] or f"exit code {r.returncode}"
        kind = classify(msg)
        raise ClaudeError(f"claude failed: {msg}", kind,
                          parse_reset(msg, clock()) if kind == "limit" else None)
    if out.get("is_error") or out.get("subtype") != "success":
        msg = str(out.get("result") or out.get("subtype") or "unknown error")[:400]
        status = out.get("api_error_status")
        kind = classify(msg, status if isinstance(status, int) else None)
        raise ClaudeError(f"Claude: {msg}", kind,
                          parse_reset(msg, clock()) if kind == "limit" else None)
    text = str(out.get("result") or "")
    data = out.get("structured_output")
    if data is None:
        data = parse_json_text(text)
    usage = out.get("usage") or {}
    return Answer(
        data=data, text=text, model=next(iter(out.get("modelUsage") or {}), model),
        input_tokens=sum(int(usage.get(k) or 0) for k in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
        output_tokens=int(usage.get("output_tokens") or 0),
        seconds=time.monotonic() - t0)
