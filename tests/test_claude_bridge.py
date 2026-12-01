import json
import subprocess
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from fake_world import T0, Clock
from gta_shorts import claude_code
from gta_shorts.claude_bridge import GUARD, Bridge, BridgeClient, describe, make_server
from gta_shorts.claude_code import ClaudeError, classify, parse_json_text, parse_reset

UTC = timezone.utc
SCORE_SCHEMA = {"title": "ScoreResponse", "type": "object", "required": ["windows"],
                "properties": {"windows": {"type": "array", "items": {"type": "object"}}}}


def reply(data=None, text=None, *, is_error=False, subtype="success", status=None,
          model="claude-opus-5-5"):
    """What `claude -p --output-format json` prints."""
    out = {"type": "result", "subtype": subtype, "is_error": is_error,
           "result": text if text is not None else json.dumps(data),
           "usage": {"input_tokens": 10, "cache_creation_input_tokens": 1000, "output_tokens": 50},
           "modelUsage": {model: {}}}
    if data is not None:
        out["structured_output"] = data
    if status is not None:
        out["api_error_status"] = status
    return json.dumps(out)


class FakeCLI:
    """Stands in for `claude -p`: answers with the next reply (the last one repeats)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []                          # (cmd, prompt)

    def __call__(self, cmd, *, input, **kw):
        self.calls.append((cmd, input))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, BaseException):
            raise r
        if isinstance(r, subprocess.CompletedProcess):
            return r
        return subprocess.CompletedProcess(cmd, 0, stdout=r, stderr="")

    def arg(self, i, flag):
        cmd = self.calls[i][0]
        return cmd[cmd.index(flag) + 1]


def openshorts_request(name="scoreresponse", schema=SCORE_SCHEMA, prompt="score these windows"):
    """The request openshorts' llm_backend.generate_json sends first."""
    return {"model": "claude", "temperature": 0.2, "stream": False,
            "messages": [{"role": "system",
                          "content": "You answer with a single JSON object and nothing else."},
                         {"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": name, "schema": schema}}}


def make_bridge(cli, clock=None, lines=None, **kw):
    return Bridge(claude="claude", model="opus", log=(lines if lines is not None else []).append,
                  runner=cli, clock=clock or Clock(), **kw)


# -- Claude Code helpers --------------------------------------------------
@pytest.mark.parametrize("message, expect", [
    ("Claude AI usage limit reached|1795269600", datetime(2026, 11, 21, 14, 0, tzinfo=UTC)),
    ("You've hit your limit · resets 3pm (UTC)", datetime(2026, 11, 21, 15, 0, tzinfo=UTC)),
    ("5-hour limit reached ∙ resets 9am (America/Chicago)", datetime(2026, 11, 21, 15, 0, tzinfo=UTC)),
    ("Session limit reached · resets at 10:30am (UTC)", datetime(2026, 11, 22, 10, 30, tzinfo=UTC)),
    ("Weekly limit reached · resets Mon 9am (UTC)", datetime(2026, 11, 23, 9, 0, tzinfo=UTC)),
    ("You've hit your limit · resets 13pm (UTC)", None),
    ("You've hit your limit", None),
])
def test_parse_reset_reads_when_the_limit_lifts(message, expect):
    assert parse_reset(message, T0) == expect            # T0: Saturday 2026-11-21 12:00 UTC


@pytest.mark.parametrize("message, status, kind", [
    ("You've hit your limit · resets 3pm", None, "limit"),
    ("Claude AI usage limit reached|1795269600", None, "limit"),
    ("API Error: Request rejected", 429, "limit"),
    ("Not logged in · Please run /login", None, "auth"),
    ("Invalid API key · Please run /login", None, "auth"),
    ("OAuth token has expired", None, "auth"),
    ("API Error: 529 Overloaded", None, "failed"),
])
def test_classify(message, status, kind):
    assert classify(message, status) == kind


def test_parse_json_text_takes_the_object_out_of_fences_and_chatter():
    assert parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_text('Here you go: {"a": [1, 2]} hope it helps') == {"a": [1, 2]}
    assert parse_json_text("no json here") is None


def test_run_raises_by_kind():
    def run(r):
        return claude_code.run("p", claude="claude", model="opus", system="s",
                               runner=FakeCLI(r), clock=lambda: T0)
    with pytest.raises(ClaudeError) as e:
        run(reply(text="Weekly limit reached · resets Mon 9am (UTC)", is_error=True))
    assert e.value.kind == "limit" and e.value.resets_at == datetime(2026, 11, 23, 9, tzinfo=UTC)
    with pytest.raises(ClaudeError) as e:
        run(reply(text="Not logged in · Please run /login", is_error=True))
    assert e.value.kind == "auth" and str(e.value) == "Claude: Not logged in · Please run /login"
    with pytest.raises(ClaudeError) as e:
        run(subprocess.TimeoutExpired("claude", 60))
    assert e.value.kind == "timeout"
    with pytest.raises(ClaudeError, match="claude failed: boom") as e:
        run(subprocess.CompletedProcess([], 1, stdout="", stderr="boom"))
    assert e.value.kind == "failed"
    ans = run(reply({"x": 1}))
    assert (ans.data, ans.model, ans.input_tokens, ans.output_tokens) == ({"x": 1}, "claude-opus-5-5", 1010, 50)


# -- the bridge -------------------------------------------------------------
def test_the_scoring_pass_runs_claude_with_its_schema_and_comes_back_like_openai():
    cli, lines = FakeCLI(reply({"windows": [{"id": "1", "score": 8}]})), []
    b = make_bridge(cli, lines=lines, score_model="sonnet")
    status, body = b.complete(openshorts_request())
    assert status == 200 and body["object"] == "chat.completion"
    assert json.loads(body["choices"][0]["message"]["content"]) == {"windows": [{"id": "1", "score": 8}]}
    assert body["usage"] == {"prompt_tokens": 1010, "completion_tokens": 50, "total_tokens": 1060}
    # No tools, the request's schema, its system prompt plus the guard, the prompt on stdin.
    assert cli.arg(0, "--model") == "sonnet" and cli.arg(0, "--tools") == ""
    assert json.loads(cli.arg(0, "--json-schema")) == SCORE_SCHEMA
    system = cli.arg(0, "--system-prompt")
    assert system.startswith("You answer with a single JSON object") and GUARD in system
    assert cli.calls[0][1] == "score these windows"
    assert any(l.startswith("score pass: claude-opus-5-5, 1,010 tokens in") for l in lines)
    # The detail pass (and anything else) gets the main model.
    b.complete(openshorts_request(name="detailresponse"))
    assert cli.arg(1, "--model") == "opus"


def test_usage_limit_pauses_until_it_resets_then_checks_claude_once():
    clock = Clock(T0)
    cli = FakeCLI(reply(text="Claude AI usage limit reached|1795269600", is_error=True))
    b = make_bridge(cli, clock)
    status, body = b.complete(openshorts_request())
    assert status == 429 and body["error"]["type"] == "claude_usage_limit"
    assert "paused until 2026-11-21T14:00:00Z" in body["error"]["message"]
    # Paused: answered at once, Claude not run again.
    assert b.complete(openshorts_request())[0] == 429 and len(cli.calls) == 1
    h = b.health()
    assert (h["ready"], h["paused_until"], h["problem_kind"]) == (False, "2026-11-21T14:00:00Z", "limit")
    assert describe(h, "http://b")[1].startswith("Claude's usage limit until 2026-11-21T14:00:00Z")
    # Reset time: the next health check asks Claude once before saying ready.
    clock.advance(hours=2)
    cli.replies = [reply(text="OK"), reply({"windows": []})]
    h = b.health()
    assert h["ready"] and h["problem"] is None and len(cli.calls) == 2
    assert cli.arg(1, "--model") == "opus" and cli.calls[1][1] == "Reply with the word OK."
    assert b.complete(openshorts_request())[0] == 200


def test_not_logged_in_pauses_briefly_and_says_how_to_fix_it():
    clock = Clock(T0)
    cli = FakeCLI(reply(text="Not logged in · Please run /login", is_error=True))
    b = make_bridge(cli, clock)
    status, body = b.complete(openshorts_request())
    assert status == 401 and "claude setup-token" in body["error"]["message"]
    assert b.health()["paused_until"] == "2026-11-21T12:10:00Z"
    clock.advance(minutes=10)
    assert not b.health()["ready"] and len(cli.calls) == 2      # checked: still not logged in
    clock.advance(minutes=1)
    assert not b.health()["ready"] and len(cli.calls) == 2      # paused again, no new check yet


def test_doctor_check_runs_claude_whatever_the_state():
    cli = FakeCLI(reply(text="OK"))
    b = make_bridge(cli)
    assert b.health(probe=False)["ready"] and cli.calls == []
    assert b.health(check=True)["ready"] and len(cli.calls) == 1


@pytest.mark.parametrize("answer, status", [
    (subprocess.TimeoutExpired("claude", 840), 504),
    (subprocess.CompletedProcess([], 1, stdout="", stderr="segfault"), 502),
    (reply(text="Sorry, I can't help with that."), 502),          # no JSON
])
def test_other_failures_are_errors_openshorts_retries_and_dont_pause(answer, status):
    b = make_bridge(FakeCLI(answer))
    assert b.complete(openshorts_request())[0] == status
    assert b.health()["ready"]


def test_bad_requests_never_look_like_a_format_rejection():
    # openshorts drops the schema and asks again when a 400/422 body says "format".
    b = make_bridge(FakeCLI(reply({})))
    status, body = b.complete({"messages": []})
    assert status == 400 and "format" not in json.dumps(body).lower()
    assert Bridge(claude=None, log=lambda s: None).complete(openshorts_request())[0] == 503


def test_json_object_and_plain_requests():
    cli = FakeCLI(reply(text='```json\n{"titles": ["a"]}\n```'))
    b = make_bridge(cli)
    req = {"messages": [{"role": "user", "content": "titles?"}],
           "response_format": {"type": "json_object"}}
    status, body = b.complete(req)
    assert status == 200 and json.loads(body["choices"][0]["message"]["content"]) == {"titles": ["a"]}
    assert "--json-schema" not in cli.calls[0][0]
    cli.replies = [reply(text="hello")]
    status, body = b.complete({"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]})
    assert body["choices"][0]["message"]["content"] == "hello" and cli.calls[1][1] == "hi"


@pytest.fixture()
def served():
    cli = FakeCLI(reply({"windows": []}))
    server = make_server(make_bridge(cli, Clock(datetime.now(UTC))), "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", cli
    server.shutdown()
    server.server_close()


def test_http_server_speaks_openai_chat_completions(served):
    url, cli = served
    r = httpx.post(f"{url}/v1/chat/completions", json=openshorts_request(), timeout=10)
    assert r.status_code == 200 and json.loads(r.json()["choices"][0]["message"]["content"]) == {"windows": []}
    assert BridgeClient(url).ready() == (True, "")
    assert [m["id"] for m in httpx.get(f"{url}/v1/models").json()["data"]] == ["opus"]
    assert httpx.get(f"{url}/nope").status_code == 404
    bad = httpx.post(f"{url}/v1/chat/completions", content=b"{nope", timeout=10)
    assert bad.status_code == 400


def test_client_when_the_bridge_is_down():
    def down(request):
        raise httpx.ConnectError("refused")
    ok, why = BridgeClient("http://claude-bridge:8765", transport=httpx.MockTransport(down)).ready()
    assert not ok and why == "the Claude bridge isn't answering at http://claude-bridge:8765"
