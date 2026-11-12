"""Public music charts, logged out, no token: Spotify's US daily chart as Kworb publishes it, and Shazam's chart CSV files.

Tested from the box on 2026-11-12. Kworb's page gives streams a day with the daily and 7-day change. Shazam's download
gives rank, artist and title for the past 7 days. Both answered 404 for a made-up chart name.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import re
import unicodedata

from ..records import Record
from ..states import SourceError, State
from .base import Context, Source

ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
TRACK_RE = re.compile(r'track/([A-Za-z0-9]{10,40})\.html">([^<]{1,300})</a>')
ARTIST_RE = re.compile(r'artist/[A-Za-z0-9]{10,40}\.html">([^<]{1,300})</a>')
PAGE_DATE_RE = re.compile(r'pagetitle">[^<]{0,200}?(\d{4})/(\d{2})/(\d{2})')
NUMBER_RE = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+|[+-]?\d+")
FEATURED_RE = re.compile(r"\s*[(\[](?:feat|ft|with|w/)[^)\]]*[)\]]|\s+(?:feat\.?|ft\.?)\s.*$", re.I)
FIRST_ARTIST_RE = re.compile(r",|&| x | feat\.? | ft\.? ", re.I)
SPOTIFY_TARGET_RE = re.compile(r"[a-z]{2}_daily")
SHAZAM_TARGET_RE = re.compile(r"(top-200|discovery)/[a-z][a-z0-9-]{1,40}")
SHAZAM_HEADER = "Rank,Artist,Title"
KWORB_CELLS = 11
NAME_MAX = 300
MAX_AGE_DAYS = 5  # Kworb runs a day or two behind Spotify


def norm(text: str) -> str:
    """Lower-case letters and digits only, with a featured-artist note removed, so two charts name a song the same way."""
    text = " ".join(text[:NAME_MAX].split())
    plain = unicodedata.normalize("NFKD", FEATURED_RE.sub("", text)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", plain).strip() or text.lower()


def sound_key(artist: str, title: str) -> str:
    """One key per song across charts: the title and the first-named artist."""
    return f"{norm(title)}|{norm(FIRST_ARTIST_RE.split(artist, maxsplit=1)[0])}"


def _number(cell: str) -> int | None:
    text = re.sub(r"<[^>]+>", "", cell).strip()
    return int(text.replace(",", "")) if NUMBER_RE.fullmatch(text) else None


class SpotifyDaily(Source):
    """Spotify's daily country chart from kworb.net: streams a day and how they moved."""

    name, platform, host = "sounds_spotify", "spotify", "kworb.net"
    good_target, bad_target = "us_daily", "zz_daily"
    required_metric = "streams"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not SPOTIFY_TARGET_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not a chart name: {target[:40]!r}")
        return self.parse(ctx, ctx.client.get(self.host, f"https://kworb.net/spotify/country/{target}.html").body, target)

    def parse(self, ctx: Context, body: str, target: str) -> list[Record]:
        chart_date = self._chart_date(ctx, body)
        rows = [cells for cells in (CELL_RE.findall(row) for row in ROW_RE.findall(body)) if cells]
        tracks = [cells for cells in rows if len(cells) >= KWORB_CELLS]  # a footer or ad row is not a chart row
        if rows and not tracks:
            raise SourceError(State.SHAPE_CHANGED, "the chart table has no rows with the expected columns")
        return [self._row(ctx, cells, target, chart_date) for cells in tracks]

    def _chart_date(self, ctx: Context, body: str) -> str:
        match = PAGE_DATE_RE.search(body)
        if not match:
            raise SourceError(State.SHAPE_CHANGED, "the chart page shows no date")
        try:
            day = dt.date(*(int(part) for part in match.groups()))
        except ValueError as exc:
            raise SourceError(State.SHAPE_CHANGED, "the chart page date is not a date") from exc
        age = (dt.datetime.fromisoformat(ctx.now).date() - day).days
        if age > MAX_AGE_DAYS:
            raise SourceError(State.STALE, f"the chart was last updated {age} days ago")
        return day.isoformat()

    def _row(self, ctx: Context, cells: list[str], target: str, chart_date: str) -> Record:
        track = TRACK_RE.search(cells[2])
        artists = ARTIST_RE.findall(cells[2]) if track else []
        position, streams = (_number(cells[0]), _number(cells[6])) if track else (None, None)
        if track is None or not artists or position is None or streams is None or position < 1 or streams < 0:
            raise SourceError(State.SHAPE_CHANGED, "a chart row has no track, artist, position or stream count")
        title, artist = html.unescape(track.group(2)), ", ".join(html.unescape(a) for a in artists)
        metrics: dict[str, float] = {"position": position, "streams": streams}
        for index, name in ((1, "position_change"), (7, "streams_change"), (8, "week_streams"), (9, "week_change")):
            value = _number(cells[index])
            if value is not None:
                metrics[name] = value
        moved = re.sub(r"<[^>]+>", "", cells[1]).strip()
        attrs = {"artist": artist, "title": title, "chart": target, "chart_date": chart_date}
        if moved == "=":
            metrics["position_change"] = 0
        elif moved in ("NEW", "RE"):
            attrs["entry"] = moved.lower()
        return self.record(ctx, url=f"https://open.spotify.com/track/{track.group(1)}", creator=html.unescape(artists[0]),
                           item_id=f"spotify:{track.group(1)}", kind="sound", text=f"{title} - {artist}", metrics=metrics, attrs=attrs)


class ShazamCharts(Source):
    """Shazam's public chart downloads: the top 200 and the discovery chart for a country. Rank only, no counts."""

    name, platform, host = "sounds_shazam", "shazam", "www.shazam.com"
    good_target, bad_target = "top-200/united-states", "top-200/no-such-country-zz91"
    required_metric = "position"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not SHAZAM_TARGET_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not a chart name: {target[:60]!r}")
        return self.parse(ctx, ctx.client.get(self.host, f"https://www.shazam.com/services/charts/csv/{target}").body, target)

    def parse(self, ctx: Context, body: str, target: str) -> list[Record]:
        lines = [line.strip() for line in body.lstrip("﻿").splitlines()]
        if not any(lines):
            return []
        if SHAZAM_HEADER not in lines:
            raise SourceError(State.SHAPE_CHANGED, "the chart file has no Rank,Artist,Title header")
        rows = [row for row in csv.reader(lines[lines.index(SHAZAM_HEADER) + 1:]) if row]
        return [self._row(ctx, row, target) for row in rows]

    def _row(self, ctx: Context, row: list[str], target: str) -> Record:
        if len(row) != 3 or not row[0].isdigit() or int(row[0]) < 1 or not row[1].strip() or not row[2].strip():
            raise SourceError(State.SHAPE_CHANGED, f"a chart row is not rank, artist, title: {str(row)[:80]}")
        artist, title = row[1].strip(), row[2].strip()
        chart = target.split("/")[0]
        return self.record(ctx, url=f"https://www.shazam.com/charts/{target}", creator=FIRST_ARTIST_RE.split(artist, maxsplit=1)[0].strip(),
                           item_id=f"shazam:{chart}:{sound_key(artist, title)}"[:200], kind="sound", text=f"{title} - {artist}",
                           metrics={"position": int(row[0])}, attrs={"artist": artist, "title": title, "chart": target})
