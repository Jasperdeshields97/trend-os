# Trend OS

Finds what is spreading on social media and measures each post against its own creator's norm. It runs once a day on the box, with no step on the Mac and no home connection, and writes dated, sourced records.

The plan and the survey behind it are in the vault: `reference/TREND_OS_PLAN_2026-11.md`.

## Rules it enforces

- **Logged out only, no official API tokens.** It has no code path for platform accounts, cookies or API tokens. It is built from free tools and our own code.
- **No bot-check bypass.** An honest user agent, one IP, no proxies, no stealth browser, no forged signatures. A block is an answer, and the source stops for the day. Blocked tries in a row wait 1, 2, 4, then 7 days before the next single try; a fifth parks the host until a person runs `unpark`.
- **No Apify, no paid API.** Python standard library, `curl`, and `yt-dlp` at a pinned version.
- **A broken scraper never reads as "no trend".** Every source runs a known-good and a known-broken probe on every run. Only a source that passes both counts as read.

## What it reads

| Source | Gives |
|---|---|
| `google_trends` | US trending searches |
| `apple_charts` | Top songs |
| `tiktok_discover_us` | US trending tags and sounds |
| `reddit_rss` | Top posts per subreddit. No scores |
| `x_timeline` | Named accounts only, through FxTwitter's free public timeline API: likes, views, replies, reposts, followers. One call every 150 s, so keep the list to 4 accounts or fewer. A third-party service; it can go away |
| `instagram_audio` | Use counts for library songs in `config/sounds.tsv` |
| `instagram_embed` | Likes, comments, views and the creator's followers per post, from Instagram's published embed page. Reads only posts whose link is known: saved, imported, listed in config, or seen before. Re-read daily, so growth shows. No post date |
| `browser_instagram_profile` | Follower and post counts for watched accounts, from the profile embed in a plain browser on the box. No post list |
| `tiktok_creators` | Views, likes, shares, saves, sound, date per video |
| `youtube_shorts` | Views per Short |
| `youtube_search` | Search results with views |
| `substack_archive` | Likes, comments, restacks and date per post |
| `linkedin_pages` | About 10 posts per public company page, with likes and dates |
| `threads_tags`, `threads_profiles` | Tag volume, follower and thread counts |
| `browser_threads` | About 5 recent posts per profile with likes, read in a plain browser on the box |

Not covered: a creator's list of recent Instagram posts (the profile page is behind a login wall for the box), Instagram search and hashtag discovery, X search. Feed a post in with the save door or an import, and the box tracks it from then on.

## Personal layer

**Outlier feed.** `feed` ranks every scored post by how far it beat its creator's median. Filters: text (quotes for an exact phrase), platform, `--min-ratio`, audience `--tier`, `--creator`, `--list`, `--since-days`, and a `--lens`:

| Lens | Means |
|---|---|
| `surge` | 5x or more its creator's median |
| `underdog` | 3x or more, from a creator under 100K followers |
| `fast_start` | Under 3 days old and already 3x or more |
| `long_runner` | Over 180 days old and 5x or more |

Every answer has a `status`. `no_match` means every relevant source and creator was read. `unknown` means something failed, was not scored, or could not be tested, and `coverage` says what.

**Watch lists.** `watch add gym tiktok somehandle`. Lists add to the next daily run, up to 15 creators each on TikTok and YouTube, and 12 on Instagram (profile size only). X has no room for watched accounts.

**Boards.** `board create swipe`, then `board save swipe URL --section Hooks`. A post the engine has scored keeps its creator, numbers and ratio. `board hooks swipe` lists opening lines, strongest first.

**Save door.** `door serve` runs a small token-protected endpoint, bound only to loopback or the tailnet, that adds any link to a board. It stores links and never fetches what it is given. `door bookmarklet --host <box-tailnet-ip>` prints a browser bookmarklet. On an iPhone, make a Shortcut that accepts shared URLs and POSTs `{"token": "...", "url": "..."}` as JSON to `http://<box-tailnet-ip>:8787/save`. The daily run then fills saved X, Threads and LinkedIn links from their public pages. Saved Instagram links are read from their embed page, and join the daily re-read.

**Your own exports.** `import path/to/like.js` or `import saved_posts.json` adds links from an X archive or an Instagram data download. The importer was written from the documented file shapes, and has not yet seen a real export. If it finds no links it says so.

**Optional manual tool: `browse`.** Not part of the daily run, the install, or the feed's coverage. It reads watched Instagram profiles in a plain, logged-out browser, at most once a day. Instagram walls the box, so it only works from a connection Instagram does not wall. Nothing depends on it. Daily Instagram data comes from the embed pages on the box.

**MCP.** `python3 -m trend_os --root DIR mcp` serves these as tools over stdio. It reads stored data and edits lists and boards. It cannot scrape, post or send. To connect it to Claude Code on the Mac, reading the box:

```bash
claude mcp add trend-os -- ssh jarvis-box "cd /opt/trend-os/app && python3 -m trend_os --root /mnt/data/trend-os/var mcp"
```

## Manual commands

**`refs`: measurement copies for the editor.** Saves small copies of the top outlier videos (TikTok, YouTube, Instagram) so a video editor can study them. Run it by hand. It is not part of `run` and not on the timer.

```bash
python3 -m trend_os --root DIR refs [--limit 6] [--platform tiktok] [--lens surge] [--list gym] \
    [--since-days 14] [--min-ratio 3] [--max-seconds 90] [--max-mb 25] [--height 480]
```

It picks from the same feed query as `feed`, skips any post already saved with state OK, and makes one `yt-dlp` call per post (pinned version, `--retries 0`, no cookies, no proxy) through the per-host limiter. Files land in `refs/<day>/`, with one row per pick in `refs/<day>/manifest.jsonl`: url, platform, creator, followers, ratio, views, posted time, lens, state (`OK`, `BLOCKED`, `SKIPPED`, `SHAPE_CHANGED`), reason, file name, bytes. It prints a JSON summary.

- **Measurement only.** The files are for study and are never reposted.
- **Expect `BLOCKED`.** Single-video reads from the box may be bot-checked. A block is recorded, stops that platform for the run, and feeds the blocked-host backoff. Nothing retries.
- **Brakes.** The limit is 10 at most. It refuses to start if `refs/` holds over 2 GB or the disk has under 5 GB free, and it never deletes a file. It exits non-zero if there is no run report or no matching post.
- The MCP tool `refs_list` reads a day's manifest rows. It downloads nothing.

## What it writes

Under `--root` (default `/mnt/data/trend-os/var`):

- `data/<source>/<day>.jsonl`: every observation, append-only.
- `runs/<day>.json`: each source's state and why.
- `out/<day>/digest.md`: coverage line, trends by funnel stage, template candidates, rising sounds.
- `out/<day>/vault_trends.jsonl`, `vault_templates.jsonl`: rows that match Creator Vault's `vault_save_trend` and `vault_save_template`.
- `out/<day>/why.jsonl`: reception, and human reasons if a model is set.
- `STATE.md`: what ran and what failed.
- `refs/<day>/`: files and `manifest.jsonl` from the manual `refs` command.

## Commands

```bash
python3 -m trend_os --root DIR run        # one run; refuses a second run the same day
python3 -m trend_os --root DIR health     # probe every source
python3 -m trend_os --root DIR selftest   # prove the health check can say red
python3 -m trend_os --root DIR digest --day 2026-11-10
python3 -m trend_os --root DIR resume     # clear the no-progress brake
python3 -m trend_os --root DIR sounds --top 20 --niche gym   # the ranked sound list; --measure N measures up to N more previews
python3 -m trend_os --root DIR unpark www.reddit.com   # clear a park or a backoff
python3 -m unittest discover -s tests -t .
```

## Sounds

Every run writes `out/<day>/sounds.json`: a ranked list of songs, overall and for each niche in `config/sources.toml`.

- **Where the list comes from.** `sounds_spotify` reads Spotify's US daily chart from kworb.net: streams a day and the 7-day change. `sounds_shazam` reads Shazam's public chart files: the US top 200 and the US discovery chart. The Apple chart and TikTok's discover list join in when they read. Songs on more charts rank higher; Shazam discovery and TikTok count 1.5 times.
- **Direction.** Rising, steady or falling comes from Spotify's 7-day change (5 % or more), or from a move of 3 places since the chart's previous day. A chart with one day of history reads "unknown".
- **Niche.** Instagram post embeds and TikTok posts name their sound. A post is in a niche when its caption or creator has a niche word, or its creator is on a watch list with the niche's name. `--niche gym` lists first the sounds those posts use, and a post that beat its creator's usual number counts that many times, so the sound of an outlier leads. Original audio is never counted as a song.
- **Measurements.** For up to 10 listed sounds a run, Apple's public search gives a 30-second preview. ffmpeg decodes it to a temporary file, the numbers are taken, and the file is deleted. Kept: level, range between the 10th and 90th percentile, spectral centroid, share under 150 Hz, onsets a second, tempo, and a step up of 6 dB or more with its time. The numbers describe the preview, not the whole song. A range under 6 dB is flagged, because the edit refuses it.
- **Not covered.** TikTok's own trending-music pages give nothing without their signed API, so there is no TikTok-wide sound chart. Tokchart sells one ($14.99 a month for daily charts); it is not used.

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

