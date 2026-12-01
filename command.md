# Commands

Run everything in Ubuntu (WSL), from `~/gta`. `gta-shorts` commands go through
`uv run`. Add `--help` to any of them for its options, e.g.
`uv run gta-shorts clip --help`.

Every `gta-shorts` command takes `-c PATH` / `--config PATH` to use another
config file (default: `./config.toml`), placed before the command name:
`uv run gta-shorts -c other.toml status`.

## gta-shorts

### Check the setup

```bash
uv run gta-shorts doctor
```
Checks ffmpeg/ffprobe, the Twitch keys, openshorts, the Claude bridge (when
Claude picks the moments), Upload-Post (when used) and Claude Code (for `rank`,
optional). Shows the posting mode and output folder.

### Explore Twitch

```bash
uv run gta-shorts discover              # top live GTA VI streams right now
uv run gta-shorts discover --top 30     # how many to list (default 15)

uv run gta-shorts vods CHANNEL          # a channel's recent VODs and their GTA VI viewer clips
uv run gta-shorts vods xqc --limit 10   # how many VODs (default 5)
```

### Clip a VOD by hand

`VOD` is a VOD id (`2935383720`) or a link (`https://www.twitch.tv/videos/2935383720`).

```bash
uv run gta-shorts plan VOD              # which stretches would be clipped (downloads nothing)
uv run gta-shorts clip VOD              # download those stretches and clip them (resumable)
```

Options for both `plan` and `clip`:

| Option | What it does |
|---|---|
| `--stretches N` | how many stretches (default from config.toml) |
| `--minutes M` | length of each stretch (default from config.toml) |
| `--start 1:23:00 --end 1:35:00` | pick the stretch by hand (both together) |

Only for `clip`:

| Option | What it does |
|---|---|
| `--dry-run` | show the plan, download nothing |
| `--keep-source` | keep the downloaded stretch after clipping |
| `--quiet` | hide openshorts' job logs |

Interrupted? Run the same command again: it picks up where it stopped.

### The watcher (finds and clips streams on its own)

```bash
uv run gta-shorts scan                  # one scan, no clipping: what it tracks and would queue
uv run gta-shorts watch --once          # one scan, clip what is ready, then exit
uv run gta-shorts watch                 # the 24/7 loop (normally runs in Docker, see below)
uv run gta-shorts watch --quiet         # same, without openshorts' job logs
uv run gta-shorts status                # tracked channels, queue, last 24 h: jobs, $, clips
uv run gta-shorts status --limit 20     # rows per list (default 10)
```

### Posting to TikTok

```bash
uv run gta-shorts posts                 # what goes out next, what's in to_post/, what was posted
uv run gta-shorts posts --days 7        # history to show (default 2 days)
uv run gta-shorts posts --limit 20      # rows per list (default 10)

uv run gta-shorts post                  # the 24/7 poster (normally runs in Docker, see below)
uv run gta-shorts post --once           # one round now: folder mode tops up runs/to_post/,
                                        # upload-post mode posts the next clip right away
```

Only with `--once` in `upload-post` mode:

```bash
uv run gta-shorts post --once --private          # post as "only me" on TikTok (a test)
uv run gta-shorts post --once --clip CLIP_PATH   # post this clip (path as `posts` shows it)
```

Keep clips off TikTok for good (one or several):

```bash
uv run gta-shorts skip 0003_name.mp4             # a file name in runs/to_post/
uv run gta-shorts skip 20261120_streamer_2600000001/stretch_003540/clip02.mp4
                                                 # or the path as `posts` shows it
```
Skipping a clip in `to_post/` takes it out of the folder without counting it
as posted.

### Rank the clips in to_post/ with Claude

```bash
uv run gta-shorts rank                  # score new clips, write runs/to_post/_RANKING.txt
uv run gta-shorts rank --fresh          # score every clip again
uv run gta-shorts rank --model sonnet   # uses less of your plan's limits (default opus)
```

One-time setup (uses your Claude subscription, no API key):

```bash
curl -fsSL https://claude.ai/install.sh | bash
claude                                  # log in with your Claude account, then /exit
```

## Start, update and stop

```bash
scripts/up.sh                           # start or update everything: openshorts, watcher, poster
```
Run it again after a `git pull`, a `config.toml` edit, an `openshorts/.env` edit
or a profile edit (`deploy/gta6_profile.txt`). Everything resumes where it left off.

```bash
git pull && scripts/up.sh               # get the latest version and apply it

docker compose ps                       # are the watcher, poster and Claude bridge running?
docker compose logs -f watcher          # follow the watcher (Ctrl-C stops following, not the watcher)
docker compose logs -f poster           # follow the poster
docker compose logs --tail 100 watcher  # its last 100 lines
docker compose stop watcher             # pause the watcher (scripts/up.sh starts it again)
docker compose stop poster              # pause the poster
docker compose exec watcher gta-shorts -c /data/config.toml status   # status from inside the container
docker ps                               # all containers, openshorts included
```

### openshorts

```bash
cd openshorts && docker compose up -d --build backend frontend && cd ..   # start/rebuild it alone
cd openshorts && docker compose logs --tail 30 backend && cd ..          # its recent logs
cd openshorts && docker compose logs -f backend                          # follow its logs
docker exec openshorts-backend nvidia-smi -L                             # the GPU is visible
```
Dashboard: http://localhost:5175

```bash
scripts/setup_openshorts.sh --gpu       # clone openshorts at the pinned commit, apply our patches
scripts/setup_openshorts.sh             # same, without the NVIDIA GPU override
```
Run it on first setup, or after changing `deploy/openshorts.pin` or `patches/`,
then `scripts/up.sh`. It never overwrites an existing `openshorts/.env`.

### The Claude bridge (Claude picks the moments instead of Gemini)

Setup is in the README, "Claude instead of Gemini".

```bash
claude setup-token                      # one time: a login token for the bridge (goes in .env)
docker compose logs -f claude-bridge    # one line per Claude call: model, tokens, seconds
docker compose stop claude-bridge       # stop it (jobs wait while openshorts still points at it)
curl -s localhost:8765/health           # is Claude ready, or paused (usage limit / login) and until when
uv run gta-shorts bridge                # run the bridge by hand (normally the claude-bridge container)
uv run gta-shorts bridge --port 8766    # same, on another port
```
`uv run gta-shorts doctor` checks the whole chain (and asks Claude one word),
and `uv run gta-shorts status` says whether jobs are waiting for Claude.

## Files and folders

```bash
explorer.exe "$(wslpath -w runs/to_post)"   # open the clips to upload in File Explorer
cat runs/to_post/_RANKING.txt               # Claude's ranking
nano config.toml                            # settings (then scripts/up.sh)
nano .env                                   # Twitch keys, UPLOAD_POST_API_KEY, CLAUDE_CODE_OAUTH_TOKEN
nano openshorts/.env                        # GEMINI_API_KEY, GEMINI_MODEL, LLM_BASE_URL, ... (then scripts/up.sh)
```

## Upkeep

```bash
uv sync                                             # install/update this project's Python packages
uv lock --upgrade-package yt-dlp && uv sync         # when Twitch downloads break; then scripts/up.sh
uv run pytest                                       # run this project's tests
uv run pytest tests/test_rank.py -q                 # one test file
```
