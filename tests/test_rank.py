import json
import re
import subprocess

import httpx
import pytest

from fake_openshorts import FakeOpenShorts
from gta_shorts import rank
from gta_shorts.openshorts_client import OpenShorts
from gta_shorts.post import Outbox
from gta_shorts.rank import RankError, make_sheet, rank_folder
from test_post import PostWorld


class FakeClaude:
    """Stands in for `claude -p`: scores each clip in the prompt by its hook."""

    def __init__(self, scores=None, reply=None):
        self.scores = scores or {}      # hook -> score
        self.reply = reply              # a canned CompletedProcess instead
        self.calls = []                 # (cmd, prompt, cwd)

    def __call__(self, cmd, *, input, cwd, **kw):
        self.calls.append((cmd, input, cwd))
        if self.reply is not None:
            return self.reply
        clips = []
        for cid, hook in re.findall(r'^## (c\d+)\n(?:.*\n)*?hook on screen: "([^"]*)"', input, re.M):
            if hook in self.scores:
                clips.append({"id": cid, "score": self.scores[hook], "why": f"why {hook}"})
        out = {"type": "result", "subtype": "success", "is_error": False,
               "result": json.dumps({"clips": clips}), "structured_output": {"clips": clips}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    def prompts(self):
        return [p for _, p, _ in self.calls]


def fake_sheet(video, dest, duration):
    assert video.exists()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"JPG")


@pytest.fixture()
def world(tmp_path):
    w = PostWorld(tmp_path, post_mode="folder", post_folder_size=3)
    w.box = Outbox(w.cfg, w.state, log=w.lines.append, clock=w.clock)
    w.dir = w.cfg.output_dir / "to_post"
    yield w
    w.state.close()


def manifest_entry(w, path):
    run, _, file = path.partition("/")
    mpath = w.cfg.output_dir / run / "manifest.json"
    m = json.loads(mpath.read_text("utf-8"))
    entry = next(c for c in m["stretches"][0]["clips"] if c["file"] == file)
    return m, mpath, entry


def set_entry(w, path, stretch=None, **fields):
    m, mpath, entry = manifest_entry(w, path)
    entry.update(fields)
    m["stretches"][0].update(stretch or {})
    mpath.write_text(json.dumps(m), encoding="utf-8")


def run_rank(w, claude, **kw):
    return rank_folder(w.cfg, w.state, claude="claude", runner=claude, sheet_maker=fake_sheet,
                       log=w.lines.append, clock=w.clock, **kw)


def three_clips(w):
    a = w.clip("v1", "alpha", 95, k=1)
    b = w.clip("v2", "bravo", 90, k=2)
    c = w.clip("v3", "charlie", 85, k=3)
    set_entry(w, b, duration=24.0, why="NPC rides a shopping cart off a pier",
              transcript="[0s] no way\n[3s] he actually did it")
    w.box.sync()
    return a, b, c


def test_claude_ranks_the_folder_and_nothing_in_it_is_renamed(world):
    three_clips(world)
    before = sorted(p.name for p in world.dir.iterdir())
    claude = FakeClaude({"hook 1": 60, "hook 2": 92, "hook 3": 75})
    ranking = run_rank(world, claude)

    assert [r["file"] for r in ranking] == [
        "0002_bravo_hook-2.mp4", "0003_charlie_hook-3.mp4", "0001_alpha_hook-1.mp4"]
    assert [(r["claude"], r["score"]) for r in ranking] == [(92, 90), (75, 85), (60, 95)]
    # One Claude run, read-only, in the folder with the contact sheets.
    [(cmd, prompt, cwd)] = claude.calls
    assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--model") + 1] == "opus"
    assert cmd[cmd.index("--tools") + 1] == "Read" and "--json-schema" in cmd
    assert cwd == str(world.cfg.output_dir / "rank")
    for r in ranking:
        key = rank.Clip(r["path"], r["file"], r["login"], r["score"]).key
        assert f"sheets/{key}.jpg" in prompt
        assert (world.cfg.output_dir / "rank" / "sheets" / f"{key}.jpg").exists()
    assert "he actually did it" in prompt and "NPC rides a shopping cart" in prompt
    assert "length: 24 s" in prompt and "(frames 2.0 s apart)" in prompt
    assert prompt.count("not available (read the subtitles") == 2   # no transcript saved
    # The ranking file sits next to the clips, best first.
    text = (world.dir / "_RANKING.txt").read_text("utf-8")
    assert text.index("0002_bravo") < text.index("0003_charlie") < text.index("0001_alpha")
    assert "why hook 2" in text
    # The poster still sees every clip where it put it: none counted as posted.
    assert sorted(p.name for p in world.dir.iterdir()) == sorted(before + ["_RANKING.txt"])
    world.box.sync()
    assert len(world.state.exported()) == 3
    assert not any("counted as posted" in l for l in world.lines)


def test_next_run_only_sends_new_clips_with_the_old_scores_as_reference(world):
    three_clips(world)
    claude = FakeClaude({"hook 1": 60, "hook 2": 92, "hook 3": 75, "hook 4": 81})
    run_rank(world, claude)
    (world.dir / "0001_alpha_hook-1.mp4").unlink()                 # posted by hand
    world.clip("v4", "delta", 80, k=4)
    world.box.sync()
    ranking = run_rank(world, claude)

    prompt = claude.prompts()[1]
    assert re.findall(r"^## (c\d+)", prompt, re.M) == ["c01"] and '"hook 4"' in prompt
    assert prompt.index('92: "hook 2"') < prompt.index('75: "hook 3"')   # reference, best first
    assert "hook 1" not in prompt                                     # gone from the folder
    assert [r["claude"] for r in ranking] == [92, 81, 75]
    # Its contact sheet and saved score went with it.
    assert len(list((world.cfg.output_dir / "rank" / "sheets").glob("*.jpg"))) == 3
    assert len(rank.load_ranks(world.cfg)) == 3

    run_rank(world, claude, fresh=True, model="sonnet")
    cmd, prompt, _ = claude.calls[2]
    assert len(re.findall(r"^## c\d+", prompt, re.M)) == 3 and "Scored before" not in prompt
    assert cmd[cmd.index("--model") + 1] == "sonnet"


def test_big_folders_go_in_batches_each_seeing_the_scores_so_far(world, monkeypatch):
    monkeypatch.setattr(rank, "BATCH", 2)
    three_clips(world)
    claude = FakeClaude({"hook 1": 60, "hook 2": 92, "hook 3": 75})
    ranking = run_rank(world, claude)
    first, second = claude.prompts()
    assert len(re.findall(r"^## c\d+", first, re.M)) == 2 and "Scored before" not in first
    assert len(re.findall(r"^## c\d+", second, re.M)) == 1 and '92: "hook 2"' in second
    assert [r["claude"] for r in ranking] == [92, 75, 60]


def test_a_clip_claude_left_out_is_listed_as_not_ranked(world):
    three_clips(world)
    run_rank(world, FakeClaude({"hook 1": 60, "hook 3": 75}))
    assert any("no score for 1 clip(s): 0002_bravo_hook-2.mp4" in l for l in world.lines)
    text = (world.dir / "_RANKING.txt").read_text("utf-8")
    assert "Not ranked" in text and text.rindex("0002_bravo") > text.index("Not ranked")
    # The next run sends only that one.
    claude = FakeClaude({"hook 2": 92})
    assert [r["claude"] for r in run_rank(world, claude)] == [92, 75, 60]
    assert re.findall(r'hook on screen: "([^"]*)"', claude.prompts()[0]) == ["hook 2"]


@pytest.mark.parametrize("stdout, code, expect", [
    (json.dumps({"type": "result", "subtype": "success", "is_error": True,
                 "result": "Not logged in · Please run /login"}), 1, "log in with your Claude"),
    (json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": False}), 1,
     "error_max_turns"),
    ("", 127, "claude failed: boom"),
])
def test_claude_errors_are_reported_and_save_nothing(world, stdout, code, expect):
    three_clips(world)
    reply = subprocess.CompletedProcess([], code, stdout=stdout, stderr="boom" if not stdout else "")
    with pytest.raises(RankError, match=expect):
        run_rank(world, FakeClaude(reply=reply))
    assert rank.load_ranks(world.cfg) == {}


def test_transcript_comes_from_openshorts_while_it_still_has_the_job(world):
    a = world.clip("v1", "alpha", 95, k=1)
    set_entry(world, a, stretch={"job_id": "job1"},
              openshorts={"start": 10.0, "end": 40.0, "video_url": "/videos/job1/x_clip_1.mp4"})
    world.box.sync()
    api = OpenShorts("http://o", transport=httpx.MockTransport(FakeOpenShorts()))
    claude = FakeClaude({"hook 1": 70})
    run_rank(world, claude, api=api)
    assert "[0s] bro got launched" in claude.prompts()[0]


def test_nothing_to_rank_or_no_claude_says_what_to_do(world, monkeypatch):
    with pytest.raises(RankError, match="no clips to rank"):
        run_rank(world, FakeClaude())
    monkeypatch.setattr(rank, "find_claude", lambda: None)
    with pytest.raises(RankError, match="install.sh"):
        rank_folder(world.cfg, world.state)


def test_a_clip_whose_sheet_fails_is_skipped_not_fatal(world):
    three_clips(world)

    def flaky(video, dest, duration):
        if "bravo" in video.name:
            raise RankError(f"{video.name}: ffmpeg could not make its contact sheet")
        fake_sheet(video, dest, duration)
    ranking = rank_folder(world.cfg, world.state, claude="claude", log=world.lines.append,
                          runner=FakeClaude({"hook 1": 60, "hook 3": 75}), sheet_maker=flaky,
                          clock=world.clock)
    assert [r["claude"] for r in ranking] == [75, 60]
    assert any(l.startswith("skipping 0002_bravo") for l in world.lines)


def test_make_sheet_tiles_frames_spread_over_the_clip(tmp_path):
    video, dest, seen = tmp_path / "a.mp4", tmp_path / "s" / "k.jpg", []
    video.write_bytes(b"x")

    def ffmpeg(cmd, **kw):
        seen.append(cmd)
        open(cmd[-1], "wb").write(b"JPG")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    make_sheet(video, dest, 31.0, runner=ffmpeg)
    assert dest.read_bytes() == b"JPG" and not list(dest.parent.glob("*.part.jpg"))
    assert seen[0][seen[0].index("-vf") + 1] == "fps=12/31.000,scale=270:-2,tile=4x3"

    def broken(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "moov atom not found")
    with pytest.raises(RankError, match="moov atom"):
        make_sheet(video, tmp_path / "t.jpg", 31.0, runner=broken)
