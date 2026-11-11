# Trend OS

Finds what is spreading on social media and measures each post against its own creator's norm. It runs once a day on the box and writes dated, sourced records.

The plan and the survey behind it are in the vault: `reference/TREND_OS_PLAN_2026-11.md`.

## Rules it enforces

- **Logged out only.** It has no code path for accounts, cookies or tokens.
- **No bot-check bypass.** An honest user agent, one IP, no proxies, no stealth browser, no forged signatures. A block is an answer, and the source stops for the day.
- **No Apify, no paid API.** Python standard library, `curl`, and `yt-dlp` at a pinned version.
- **A broken scraper never reads as "no trend".** Every source runs a known-good and a known-broken probe on every run. Only a source that passes both counts as read.

## What it reads

| Source | Gives |
|---|---|
| `google_trends` | US trending searches |
| `apple_charts` | Top songs |
| `tiktok_discover` | Trending tags and sounds. The list follows the box's region, which is Germany |
| `reddit_rss` | Top posts per subreddit. No scores |
| `x_syndication` | Named accounts only. X answered 429 after a few calls, so expect this source to read RATE_LIMITED often |
| `instagram_audio` | Use counts for library songs in `config/sounds.tsv` |
| `tiktok_creators` | Views, likes, shares, saves, sound, date per video |
| `youtube_shorts` | Views per Short |
| `youtube_search` | Search results with views |

Not covered, because a logged-out client cannot read them: Instagram profiles and discovery, Threads posts, LinkedIn.

## Personal layer

**Outlier feed.** `feed` ranks every scored post by how far it beat its creator's median. Filters: text (quotes for an exact phrase), platform, `--min-ratio`, audience `--tier`, `--creator`, `--list`, `--since-days`, and a `--lens`:

| Lens | Means |
|---|---|
| `surge` | 5x or more its creator's median |
| `underdog` | 3x or more, from a creator under 100K followers |
| `fast_start` | Under 3 days old and already 3x or more |
| `long_runner` | Over 180 days old and 5x or more |

Every answer has a `status`. `no_match` means every relevant source and creator was read. `unknown` means something failed, was not scored, or could not be tested, and `coverage` says what.

**Watch lists.** `watch add gym tiktok somehandle`. Lists add to the next daily run, up to 15 creators each on TikTok and YouTube. X has no room for watched accounts.

**Boards.** `board create swipe`, then `board save swipe URL --section Hooks`. A post the engine has scored keeps its creator, numbers and ratio. `board hooks swipe` lists opening lines, strongest first.

**Save door.** `door serve` runs a small token-protected endpoint, bound only to loopback or the tailnet, that adds any link to a board. It stores links and never fetches what it is given. `door bookmarklet --host 100.94.214.125` prints a browser bookmarklet. On an iPhone, make a Shortcut that accepts shared URLs and POSTs `{"token": "...", "url": "..."}` as JSON to `http://100.94.214.125:8787/save`. The daily run then fills saved X, Threads, LinkedIn and Instagram links from their public pages.

**Your own exports.** `import path/to/like.js` or `import saved_posts.json` adds links from an X archive or an Instagram data download. The importer was written from the documented file shapes, and has not yet seen a real export. If it finds no links it says so.

**Instagram browse.** Instagram walls the box, so this runs from the Mac: `TREND_OS_BROWSER=agent-browser python3 -m trend_os --root DIR browse`. It reads up to 3 watched profiles a day, slowly. Copy its `data/browser_instagram` folder and `state/browse_report.json` to the box to include them in the feed.

**MCP.** `python3 -m trend_os --root DIR mcp` serves these as tools over stdio. It reads stored data and edits lists and boards. It cannot scrape, post or send. To connect it to Claude Code on the Mac, reading the box:

```bash
claude mcp add trend-os -- ssh jarvis-box "cd /opt/trend-os/app && python3 -m trend_os --root /mnt/data/trend-os/var mcp"
```

| `substack_archive` | Likes, comments, restacks and date per post |
| `linkedin_pages` | About 10 posts per public company page, with likes and dates |
| `threads_tags`, `threads_profiles` | Tag volume, follower and thread counts |
| `browser_threads` | About 5 recent posts per profile with likes, read in a plain browser |
| `browser_instagram` | Profile size and recent posts with likes. Runs from a home connection, with `browse` |

## What it writes

Under `--root` (default `/mnt/data/trend-os/var`):

- `data/<source>/<day>.jsonl`: every observation, append-only.
- `runs/<day>.json`: each source's state and why.
- `out/<day>/digest.md`: coverage line, trends by funnel stage, template candidates, rising sounds.
- `out/<day>/vault_trends.jsonl`, `vault_templates.jsonl`: rows that match Creator Vault's `vault_save_trend` and `vault_save_template`.
- `out/<day>/why.jsonl`: reception, and human reasons if a model is set.
- `STATE.md`: what ran and what failed.

## Commands

```bash
python3 -m trend_os --root DIR run        # one run; refuses a second run the same day
python3 -m trend_os --root DIR health     # probe every source
python3 -m trend_os --root DIR selftest   # prove the health check can say red
python3 -m trend_os --root DIR digest --day 2026-11-10
python3 -m trend_os --root DIR resume     # clear the no-progress brake
python3 -m trend_os --root DIR unpark www.reddit.com
python3 -m unittest discover -s tests -t .
```

## Scoring

`ratio = post metric / median of that creator's last 30 other posts`. It needs 12 other posts, and a post only counts as mature after two snapshots 12 hours apart. So **template candidates and rising sounds stay empty on day one.** They start after the second daily run.

A template candidate needs a ratio of 3x or more, maturity, and the same hook shape or sound on two separate creators.

## The "why" layer

Reception is measured. Records can only claim "reach" until 90 days of data exist. Human reasons need a model, and are off by default. Set both or neither:

- `TREND_OS_WHY_CMD`: command that takes a prompt as its last argument and prints a JSON list.
- `TREND_OS_CHECK_CMD`: a different model, which prints PASS or FAIL.

Without them each record says `needs_model`.

## Deploy

From the Mac, in this repo:

```bash
tar --exclude=__pycache__ -czf - trend_os config deploy | ssh jarvis-box 'rm -rf /tmp/trend-os-src && mkdir -p /tmp/trend-os-src && tar -xzf - -C /tmp/trend-os-src && bash /tmp/trend-os-src/deploy/install.sh'
```

`deploy/install.sh` copies the code and enables the daily timer. It refuses if `/mnt/data` is not mounted, or if `/` or `/mnt/data` has under 1 GB free. It needs no keys. Loop details are in `docs/LOOP.md`.

The first live run from the box is in `docs/first-run-2026-11-11/`.
