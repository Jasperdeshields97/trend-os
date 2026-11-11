# Trend OS

Finds what is spreading on social media and measures each post against its own creator's norm. It runs once a day on the box, with no step on the Mac and no home connection, and writes dated, sourced records.

The plan and the survey behind it are in the vault: `reference/TREND_OS_PLAN_2026-11.md`.

## Rules it enforces

- **Logged out, with one exception.** It has no code path for logins, cookies or session tokens. The one exception is Meta's official Graph API for Instagram, behind a token Jasper connects himself. That source only reads, and it is off until the token exists.
- **No bot-check bypass.** An honest user agent, one IP, no proxies, no stealth browser, no forged signatures. A block is an answer, and the source stops for the day.
- **No Apify, no paid API.** Python standard library, `curl`, and `yt-dlp` at a pinned version. Meta's Graph API has no per-call price.
- **A broken scraper never reads as "no trend".** Every source runs a known-good and a known-broken probe on every run. Only a source that passes both counts as read.

## What it reads

| Source | Gives |
|---|---|
| `google_trends` | US trending searches |
| `apple_charts` | Top songs |
| `tiktok_discover_us` | US trending tags and sounds |
| `reddit_rss` | Top posts per subreddit. No scores |
| `x_syndication` | Named accounts only. X answered 429 after a few calls, so expect this source to read RATE_LIMITED often |
| `instagram_audio` | Use counts for library songs in `config/sounds.tsv` |
| `instagram_graph` | Business and Creator accounts: followers, and the last 25 posts with likes, comments and views. Needs a Meta token, and is off until one exists. See "Instagram: connect a Meta token" below |
| `tiktok_creators` | Views, likes, shares, saves, sound, date per video |
| `youtube_shorts` | Views per Short |
| `youtube_search` | Search results with views |
| `substack_archive` | Likes, comments, restacks and date per post |
| `linkedin_pages` | About 10 posts per public company page, with likes and dates |
| `threads_tags`, `threads_profiles` | Tag volume, follower and thread counts |
| `browser_threads` | About 5 recent posts per profile with likes, read in a plain browser on the box |

Not covered: personal (non-professional) Instagram accounts, Instagram search and hashtag discovery, X search. A source that is off shows as `OFF` in every run report and digest, so its absence never reads as "no trend".

## Personal layer

**Outlier feed.** `feed` ranks every scored post by how far it beat its creator's median. Filters: text (quotes for an exact phrase), platform, `--min-ratio`, audience `--tier`, `--creator`, `--list`, `--since-days`, and a `--lens`:

| Lens | Means |
|---|---|
| `surge` | 5x or more its creator's median |
| `underdog` | 3x or more, from a creator under 100K followers |
| `fast_start` | Under 3 days old and already 3x or more |
| `long_runner` | Over 180 days old and 5x or more |

Every answer has a `status`. `no_match` means every relevant source and creator was read. `unknown` means something failed, was not scored, or could not be tested, and `coverage` says what.

**Watch lists.** `watch add gym tiktok somehandle`. Lists add to the next daily run, up to 15 creators each on TikTok and YouTube, and 30 on Instagram once a Meta token is connected. X has no room for watched accounts.

**Boards.** `board create swipe`, then `board save swipe URL --section Hooks`. A post the engine has scored keeps its creator, numbers and ratio. `board hooks swipe` lists opening lines, strongest first.

**Save door.** `door serve` runs a small token-protected endpoint, bound only to loopback or the tailnet, that adds any link to a board. It stores links and never fetches what it is given. `door bookmarklet --host 100.94.214.125` prints a browser bookmarklet. On an iPhone, make a Shortcut that accepts shared URLs and POSTs `{"token": "...", "url": "..."}` as JSON to `http://100.94.214.125:8787/save`. The daily run then fills saved X, Threads and LinkedIn links from their public pages. Saved Instagram links get what the logged-out page shows, which is often a login wall.

**Your own exports.** `import path/to/like.js` or `import saved_posts.json` adds links from an X archive or an Instagram data download. The importer was written from the documented file shapes, and has not yet seen a real export. If it finds no links it says so.

**Optional manual tool: `browse`.** Not part of the daily run, the install, or the feed's coverage. It reads watched Instagram profiles in a plain, logged-out browser, at most once a day. Instagram walls the box, so it only works from a connection Instagram does not wall. Nothing depends on it. Daily Instagram data comes from `instagram_graph`.

**MCP.** `python3 -m trend_os --root DIR mcp` serves these as tools over stdio. It reads stored data and edits lists and boards. It cannot scrape, post or send. To connect it to Claude Code on the Mac, reading the box:

```bash
claude mcp add trend-os -- ssh jarvis-box "cd /opt/trend-os/app && python3 -m trend_os --root /mnt/data/trend-os/var mcp"
```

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

## Instagram: connect a Meta token

`instagram_graph` uses Meta's Business Discovery API. It reads public **Business and Creator** accounts only. It cannot read personal accounts. Meta does not charge for it. It stays `OFF` until the token file below exists. Jasper does these steps himself.

**What the code does with the token.** It makes one kind of call: `GET /v27.0/{your-ig-user-id}?fields=business_discovery.username(NAME){...}`. It never posts, comments, messages or edits. The token never goes into a command line, a log or a stored record. curl reads it from a private temporary file, which is deleted after each call.

**Decide first which Instagram account to use.** Business Discovery runs as one Instagram professional account, which must be linked to a Facebook Page. That can be the main account or a separate one. The calls only read, but they are made in that account's name.

1. **Instagram professional account.** In the Instagram app: Settings → Account type and tools → Switch to professional account. Business or Creator both work.
2. **Facebook Page, linked.** Make a Facebook Page if there is none. In the Page's settings → Linked accounts → Instagram, connect the account from step 1.
3. **Meta app.** At developers.facebook.com → My Apps → Create app. Choose the use case for Instagram with Facebook Login for Business, app type Business. Add the Instagram product with "API setup with Facebook login". Standard Access is enough when only your own account uses the app, so no App Review is needed.
4. **User token.** Open the Graph API Explorer (developers.facebook.com/tools/explorer). Pick the app, then "User Token". Add these permissions: `instagram_basic`, `instagram_manage_insights`, `pages_show_list`, `pages_read_engagement`. If the Page sits in a Business Manager, also add `ads_read`. Click Generate Access Token and approve.
5. **Make it last 60 days.** Paste the token into the Access Token Debugger (developers.facebook.com/tools/debug/accesstoken) and click "Extend Access Token". Copy the long-lived token.
6. **Your Instagram user ID.** In the Explorer, run `me/accounts` and copy the Page's `id`. Then run `{page-id}?fields=instagram_business_account` and copy that `id`. It is all digits.
7. **Put it on the box.** This writes a root-only file and keeps the token out of shell history. Run the command, paste one line of JSON, press Return, then Ctrl-D:

```bash
ssh jarvis-box 'install -d -m 700 /etc/trend-os && umask 077 && cat > /etc/trend-os/meta.json'
```

```json
{"ig_user_id": "17841400000000000", "access_token": "EAA..."}
```

8. **Check it.** Expect `instagram_graph: OK`. The check reads Meta's own documented example account, `bluebottle`, and a made-up name that must fail.

```bash
ssh jarvis-box 'cd /opt/trend-os/app && python3 -m trend_os --root /mnt/data/trend-os/var health' | grep instagram_graph
```

9. **Choose who to read.** `watch add LIST instagram HANDLE`, up to 30 accounts. Each is one call a day, 20 s apart, at most 40 calls a day.

**Renew every 60 days.** A dead token shows `instagram_graph BLOCKED: Meta refused the token (code 190)`, and the source stops for that day. Repeat steps 4, 5 and 7. To revoke access at any time: Facebook → Settings → Business integrations → remove the app.

**Not yet proven live.** No token existed when this was built. The tests use answers shaped like Meta's documented examples, not recorded live calls. Meta's docs do not give the error code for a missing or personal account. The code reads code 110 with subcode 2207013 as "no such account", and any other unknown code as a changed shape. Confirm both on the first live run, then replace the test fixtures with recorded answers.

## Deploy

From the Mac, in this repo:

```bash
tar --exclude=__pycache__ -czf - trend_os config deploy | ssh jarvis-box 'rm -rf /tmp/trend-os-src && mkdir -p /tmp/trend-os-src && tar -xzf - -C /tmp/trend-os-src && bash /tmp/trend-os-src/deploy/install.sh'
```

`deploy/install.sh` copies the code and enables the daily timer. It refuses if `/mnt/data` is not mounted, or if `/` or `/mnt/data` has under 1 GB free. It needs no keys. Loop details are in `docs/LOOP.md`.

The first live run from the box is in `docs/first-run-2026-11-11/`.
