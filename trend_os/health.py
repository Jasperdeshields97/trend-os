"""The per-source check. The known-good target must give data and the known-broken target must fail."""
from __future__ import annotations

from dataclasses import dataclass

from .records import Record
from .sources.base import Context, Source
from .states import SourceError, State

INCONCLUSIVE = (State.RATE_LIMITED, State.UNREACHABLE, State.BLOCKED)


@dataclass(frozen=True)
class Health:
    state: State
    detail: str


def safe_fetch(source: Source, ctx: Context, target: str) -> list[Record]:
    """Fetch, turning any adapter crash into a verdict so one bad page cannot end the whole run."""
    try:
        return source.fetch(ctx, target)
    except SourceError:
        raise
    except Exception as exc:  # noqa: BLE001 - a crash on scraped input is a verdict, not a stop
        raise SourceError(State.SHAPE_CHANGED, f"adapter crashed: {exc!r}") from exc


def probe(source: Source, ctx: Context) -> Health:
    """Return the source's verdict. OK needs both halves to hold, and the scored metric must be present."""
    try:
        good = safe_fetch(source, ctx, source.good_target)
    except SourceError as exc:
        return Health(exc.state, f"known-good target failed: {exc.detail}")
    if not good:
        return Health(State.EMPTY, "known-good target returned nothing")
    if source.required_metric and not any(source.required_metric in r.metrics for r in good):
        return Health(State.SHAPE_CHANGED, f"known-good target has no {source.required_metric}: nothing could be scored")
    try:
        bad = safe_fetch(source, ctx, source.bad_target)
    except SourceError as exc:
        if exc.state in INCONCLUSIVE:
            return Health(exc.state, f"known-broken control was inconclusive: {exc.detail}")
        return Health(State.OK, f"good target gave {len(good)}; control failed as it should ({exc.state.value})")
    if bad:
        return Health(State.SHAPE_CHANGED, f"known-broken control returned {len(bad)} records: the parser accepts garbage")
    return Health(State.OK, f"good target gave {len(good)}; control returned nothing")
