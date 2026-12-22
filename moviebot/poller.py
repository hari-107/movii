"""Background booking check loop.

Deliberately free of Telegram types: the bot injects `notify` and `admin_alert` callables,
so this module can be tested with plain fakes.

Three entry points share one evaluate/send/record path:
  run_once         the main cycle, every few minutes, over every pending target
  run_window_once  a cheaper, more frequent pass for "N minutes before each show" favourites
  check_now        /check and right after a /watch pick
A per-target asyncio.Lock around evaluate+send+record (with sent keys and marks re-read
inside it) keeps them from double-sending when they overlap. Network calls stay outside it.
"""

from __future__ import annotations

import asyncio
import html
import logging
import random
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Literal

from moviebot.models import (
    AVAILABILITY_ALMOST_FULL,
    AVAILABILITY_FILLING_FAST,
    BookingStatus,
    City,
    FavouriteTheatre,
    Movie,
    Show,
    Target,
    Theatre,
    VenueShows,
    Watch,
    price_ok,
)
from moviebot.providers.base import Provider, ProviderBlocked, ProviderError

if TYPE_CHECKING:
    from moviebot.storage import Store

log = logging.getLogger(__name__)

Notify = Callable[[int, str, str | None], Awaitable[None]]  # (chat_id, html_text, url)
AdminAlert = Callable[[str], Awaitable[None]]  # (html_text)

FAILURE_ALERT_THRESHOLD = 3  # consecutive failing cycles before the admin hears about it
DEFAULT_DELAY_RANGE = (1.0, 3.0)  # seconds between provider calls, to stay polite
DEFAULT_WINDOW_INTERVAL = 180.0  # seconds between near-showtime passes
MAX_DATES_SHOWN = 6
MAX_SHOWS_LISTED = 6  # show times in one per-show alert
MAX_THEATRES_NAMED = 3  # theatre names listed inline, e.g. "Not yet at: A, B, C +2 more"
MAX_THEATRE_NAME_LEN = 40  # per name, in those inline lists
# The main cycle also asks for the date `now + N + this` falls on (when it is a later date
# than today), so shows just after midnight are known before their alert window opens.
LOOKAHEAD_SLACK_MINUTES = 30

# What to send one watch once its target is open.
FINAL = "final"  # no favourites: "open in your city"; the watch is then done
CITY_ALERT = "city"  # "open in your city, not yet at your theatres"; the watch keeps going
THEATRES_ALERT = "theatres"  # "open at your theatres" for open-rule favourites
SHOW_ALERT = "show"  # "tickets available, starts in N min" for per-show favourites
Decision = Literal["final", "city"] | None
MessageKind = Literal["final", "city", "theatres", "show"]
WatchState = Literal["not_open", "open_city", "open_theatres", "waiting_show", "error", "gone"]

OPEN_KEY = "open"  # show_key of the one-off "bookings open at this theatre" alert

# Quiet hours are read in the provider's local time. BookMyShow is India-only and IST has
# been a fixed +05:30 since 1945 (no DST), so a fixed offset avoids depending on the system
# tz database, as moviebot.providers.bookmyshow does for the same reason.
LOCAL_TZ = timezone(timedelta(hours=5, minutes=30), "IST")
# Alert kinds quiet hours can hold. A per-show alert is never held: it is tied to one
# showtime, so holding it until morning would deliver it after the show has started, and the
# user opted into show-time alerts for that theatre explicitly.
QUIET_KINDS = frozenset({FINAL, CITY_ALERT, THEATRES_ALERT})
MAX_TIMES_LISTED = 5  # clock times printed on one theatre's line in an "open" alert
MAX_DATES_DETAILED = 2  # dates that get their clock times spelled out under a theatre


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _always_true(chat_id: int) -> bool:
    return True


# --- time helpers -----------------------------------------------------------------------------


def _parse_time(value: str | None) -> datetime | None:
    """Aware datetime, or None if missing, unparseable or without an offset."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _show_end(show: Show, start: datetime) -> datetime:
    """When the show stops being worth an alert: booking_closes if known, else its start."""
    return _parse_time(show.booking_closes) or start


def _starts_after(show: Show, now: datetime) -> bool:
    """True if the show starts after `now`. An unparseable start counts (don't hide a match)."""
    start = _parse_time(show.start)
    return start is None or start > now


def _not_ended(show: Show, now: datetime) -> bool:
    start = _parse_time(show.start)
    return start is None or now < _show_end(show, start)


def _is_due(show: Show, minutes: int, now: datetime) -> bool:
    """Inside the per-show window: from `minutes` before the start until booking closes."""
    start = _parse_time(show.start)
    if start is None:
        return False
    return start - timedelta(minutes=minutes) <= now < _show_end(show, start)


def in_quiet_hours(window: tuple[int, int] | None, now: datetime, tz: tzinfo = LOCAL_TZ) -> bool:
    """Whether `now` is inside a (start, end) quiet window, both minutes from midnight in `tz`.

    The window is half-open [start, end), so an alert fires the minute it ends. start > end
    crosses midnight: 22:00-08:00 is (1320, 480) and covers 23:00 and 02:00 but not 09:00.
    """
    if window is None:
        return False
    start, end = window
    local = now.astimezone(tz)
    minute = local.hour * 60 + local.minute
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end


def _show_dates(shows: Iterable[Show]) -> list[str]:
    return sorted({s.start[:10] for s in shows})


def _status_tz(status: BookingStatus | None) -> tzinfo | None:
    """The offset the provider reports show times in, taken from any known show."""
    if status is None:
        return None
    for venue in status.venues:
        for show in venue.shows:
            start = _parse_time(show.start)
            if start is not None:
                return start.tzinfo
    return None


def _lookahead_dates(now: datetime, tz: tzinfo, minutes: float) -> tuple[str, ...]:
    """Today and the date `minutes` from now, in `tz`; () when they are the same day."""
    today = now.astimezone(tz).date()
    later = (now + timedelta(minutes=minutes)).astimezone(tz).date()
    if later == today:
        return ()
    return (today.isoformat(), later.isoformat())


# --- per-watch decision -----------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedMessage:
    """One alert to send, and what to record once it was sent."""

    kind: MessageKind
    text: str  # HTML
    url: str | None
    record: tuple[tuple[str, str], ...] = ()  # theatre alert keys to record after sending
    mark_notified: bool = False  # the watch is done once this was sent
    mark_city_notified: bool = False


@dataclass(frozen=True)
class Plan:
    """What one watch should get for one BookingStatus. Built by evaluate(); no side effects."""

    state: WatchState
    messages: tuple[PlannedMessage, ...] = ()
    # End the watch now without sending anything (everything it waited for was sent before).
    mark_notified: bool = False
    # Favourites with matching shows (open-rule: future shows or "open" already sent;
    # per-show: shows not yet over), in favourites order. For the /check line.
    open_at: tuple[FavouriteTheatre, ...] = ()
    waiting: tuple[FavouriteTheatre, ...] = ()  # the per-show ones among open_at


def evaluate(
    status: BookingStatus,
    favourites: Sequence[FavouriteTheatre],
    sent_keys: Collection[tuple[str, str]],
    city_notified: bool,
    checked_theatres: Collection[str],
    now: datetime,
    *,
    movie: Movie,
    city: City,
    provider_display: str = "",
    shows_only: bool = False,
) -> Plan:
    """Decide what one watch gets for `status`.

    - not open: nothing.
    - no favourites: the final "open in City" alert; the watch ends once it was sent.
    - open-rule favourites (before_show_minutes None) without a sent ("code", "open") key
      that have matching shows starting in the future: one "open at your theatres" message.
    - per-show favourites (N min): each matching show with start - N <= now < booking
      closes (else start) whose (code, start) key isn't sent; one message per theatre.
    - city alert, once: no favourite has any matching show (past ones too), and no theatre
      alert was ever sent for this watch.
    - the watch ends when it has no per-show favourite and every open-rule favourite has
      had its "open" alert.
    - a favourite whose code isn't in `checked_theatres` (added after the check was
      planned) is deferred: it gets nothing, blocks the city alert and the watch's end.

    `shows_only` (the window pass): only the per-show messages, no other alerts or marks.
    """
    if not status.open:
        return Plan("not_open")
    url = booking_url(movie, status)
    if not favourites:
        if shows_only:
            return Plan("open_city")
        text = format_open_alert(movie, city, provider_display, status)
        return Plan("open_city", (PlannedMessage(FINAL, text, url, mark_notified=True),))

    checked = set(checked_theatres)
    venues: dict[str, VenueShows] = {}
    for venue in status.venues:
        venues.setdefault(venue.theatre.code, venue)

    counted: list[FavouriteTheatre] = []
    deferred = False
    seen: set[str] = set()
    for fav in favourites:
        code = fav.theatre.code
        if code in seen:
            continue
        seen.add(code)
        if code in checked:
            counted.append(fav)
        else:
            deferred = True

    any_match = False
    has_per_show = False
    all_open_done = True
    new_open: list[tuple[FavouriteTheatre, list[Show]]] = []
    open_at: list[FavouriteTheatre] = []
    waiting: list[FavouriteTheatre] = []
    show_messages: list[PlannedMessage] = []
    for fav in counted:
        code = fav.theatre.code
        venue = venues.get(code)
        matching = [s for s in (venue.shows if venue else ()) if fav.show_matches(s)]
        any_match = any_match or bool(matching)
        if fav.before_show_minutes is None:
            future = [s for s in matching if _starts_after(s, now)]
            already = (code, OPEN_KEY) in sent_keys
            if future or already:
                open_at.append(fav)
            if future and not already:
                new_open.append((fav, future))
            elif not already:
                all_open_done = False
            continue

        has_per_show = True
        if any(_not_ended(s, now) for s in matching):
            open_at.append(fav)
            waiting.append(fav)
        due = [
            s for s in matching
            if _is_due(s, fav.before_show_minutes, now) and (code, s.start) not in sent_keys
        ]
        if due:
            due.sort(key=lambda s: s.start)
            show_messages.append(
                PlannedMessage(
                    SHOW_ALERT,
                    format_show_alert(movie, fav, due, now),
                    next((s.url for s in due if s.url), None) or url,
                    record=tuple((code, s.start) for s in due),
                )
            )

    if any(f.before_show_minutes is None for f in open_at):
        state: WatchState = "open_theatres"
    elif waiting:
        state = "waiting_show"
    else:
        state = "open_city"
    if shows_only:
        return Plan(state, tuple(show_messages), open_at=tuple(open_at), waiting=tuple(waiting))

    ends = not deferred and not has_per_show and all_open_done
    messages: list[PlannedMessage] = []
    if new_open:
        messages.append(
            PlannedMessage(
                THEATRES_ALERT,
                format_theatre_rules_alert(movie, city, provider_display, new_open),
                url,
                record=tuple((fav.theatre.code, OPEN_KEY) for fav, _ in new_open),
                mark_notified=ends,
            )
        )
    messages.extend(show_messages)
    if not city_notified and not deferred and not any_match and not sent_keys:
        messages.append(
            PlannedMessage(
                CITY_ALERT,
                format_city_alert(movie, city, [f.theatre for f in counted]),
                url,
                mark_city_notified=True,
            )
        )
    return Plan(
        state,
        tuple(messages),
        mark_notified=ends and not new_open,
        open_at=tuple(open_at),
        waiting=tuple(waiting),
    )


def _theatre_of(t: Theatre | FavouriteTheatre) -> Theatre:
    return t.theatre if isinstance(t, FavouriteTheatre) else t


def matching_venues(
    status: BookingStatus, favourites: Sequence[Theatre | FavouriteTheatre]
) -> list[VenueShows]:
    """The user's favourite theatres that have shows, in the user's favourites order."""
    if not status.open or not favourites:
        return []
    by_code: dict[str, VenueShows] = {}
    for venue in status.venues:
        by_code.setdefault(venue.theatre.code, venue)
    matches: list[VenueShows] = []
    seen: set[str] = set()
    for fav in favourites:
        code = _theatre_of(fav).code
        venue = by_code.get(code)
        if venue is not None and code not in seen:
            seen.add(code)
            matches.append(venue)
    return matches


def decide(
    status: BookingStatus, favourites: Sequence[Theatre | FavouriteTheatre], city_notified: bool
) -> tuple[Decision, list[VenueShows]]:
    """Legacy rule-less decision (kept for callers that don't use check_now yet).

    - not open: nothing
    - no favourites: the final alert (open anywhere in the city counts)
    - a favourite has shows: the final alert naming those theatres
    - favourites, none open: the city alert, once
    """
    if not status.open:
        return None, []
    if not favourites:
        return FINAL, []
    venues = matching_venues(status, favourites)
    if venues:
        return FINAL, venues
    return (None if city_notified else CITY_ALERT), []


# --- message formatting (shared with bot.py) ------------------------------------------------


def format_iso_date(value: str, with_weekday: bool = True, with_year: bool = False) -> str:
    """'2026-12-18' -> 'Fri 18 Dec' (or '18 Dec 2026'). Unparseable input is returned as is."""
    try:
        d = date.fromisoformat(value[:10])
    except ValueError:
        return value
    text = f"{d.day} {d:%b}"
    if with_weekday:
        text = f"{d:%a} {text}"
    if with_year:
        text = f"{text} {d.year}"
    return text


def _urgency(shows: Iterable[Show]) -> str:
    """"almost full" / "filling fast" for a group of shows, worst first; "" when neither
    applies or the provider didn't say."""
    states = {s.availability for s in shows}
    if AVAILABILITY_ALMOST_FULL in states:
        return "almost full"
    if AVAILABILITY_FILLING_FAST in states:
        return "filling fast"
    return ""


def _cheapest(shows: Iterable[Show]) -> int | None:
    """The lowest price band low end across these shows, or None if none is tagged."""
    lows = [band.low for show in shows for band in show.price_bands]
    return min(lows) if lows else None


def format_times(shows: Iterable[Show], day: str, limit: int = MAX_TIMES_LISTED) -> str:
    """Distinct clock times of the shows on ISO date `day`, earliest first, capped.

    Sold-out shows are left out: the point is what the user can still book.
    """
    starts = sorted({s.start for s in shows if s.start[:10] == day and s.available})
    labels: list[str] = []
    for start in starts:
        parsed = _parse_time(start)
        if parsed is None:
            continue
        label = _clock_time(parsed)
        if label not in labels:
            labels.append(label)
    shown = ", ".join(labels[:limit])
    if len(labels) > limit:
        shown += f" +{len(labels) - limit} more"
    return shown


def _showtimes_line(shows: Sequence[Show], day: str, indent: str = "") -> str | None:
    """"Wed 30 Dec: 10:15 AM, 6:50 PM · ⚡ filling fast" for one date, or None if no times."""
    times = format_times(shows, day)
    if not times:
        return None
    line = f"{indent}{html.escape(format_iso_date(day))}: {times}"
    urgency = _urgency([s for s in shows if s.start[:10] == day and s.available])
    if urgency:
        line += f" · ⚡ {urgency}"
    return line


def format_show_dates(dates: Iterable[str], limit: int = MAX_DATES_SHOWN) -> str:
    dates = list(dates)
    shown = ", ".join(html.escape(format_iso_date(d)) for d in dates[:limit])
    if len(dates) > limit:
        shown += f" +{len(dates) - limit} more"
    return shown


def _clock_time(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def format_show_time(start: datetime, now: datetime) -> str:
    """In the show's own offset: 'today 6:50 PM', 'tomorrow 12:15 AM', 'Thu 17 Dec 6:50 PM'."""
    today = now.astimezone(start.tzinfo).date()
    day = start.date()
    if day == today:
        prefix = "today"
    elif day == today + timedelta(days=1):
        prefix = "tomorrow"
    else:
        prefix = f"{start:%a} {start.day} {start:%b}"
    return f"{prefix} {_clock_time(start)}"


def _format_minutes(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _show_when(show: Show, now: datetime) -> str:
    start = _parse_time(show.start)
    if start is None:
        return html.escape(show.start)
    text = format_show_time(start, now)
    seconds = (start - now).total_seconds()
    if seconds <= 0:
        return f"{text} (started)"
    if seconds < 60:
        return f"{text} (starts in under a minute)"
    return f"{text} (starts in {_format_minutes(int(seconds // 60))})"


def format_show_alert(
    movie: Movie, fav: FavouriteTheatre, shows: Sequence[Show], now: datetime
) -> str:
    """Per-show alert; several shows due at once are listed one per line."""
    price = f" up to ₹{fav.max_price}" if fav.max_price is not None else ""
    head = (
        f"⏰ Tickets{price} are available for <b>{html.escape(movie.title)}</b> "
        f"at {html.escape(fav.theatre.name or fav.theatre.code)}"
    )
    whens = [_show_when(s, now) for s in shows]
    if len(whens) == 1:
        return f"{head}: {whens[0]}"
    lines = [f"{head}:"] + [f"• {w}" for w in whens[:MAX_SHOWS_LISTED]]
    if len(whens) > MAX_SHOWS_LISTED:
        lines.append(f"+{len(whens) - MAX_SHOWS_LISTED} more")
    return "\n".join(lines)


def format_open_alert(movie: Movie, city: City, provider_display: str, status: BookingStatus) -> str:
    """HTML alert text for an open booking. Titles and names are escaped here.

    Lists the first date's clock times when they are known, since that is the date the
    booking button opens; the remaining dates follow as "Also showing".
    """
    text = (
        f"🎟 Bookings are open for <b>{html.escape(movie.title)}</b> "
        f"in {html.escape(city.name)} on {html.escape(provider_display)}"
    )
    if not status.show_dates:
        return text
    shows = [s for venue in status.venues for s in venue.shows]
    first = status.show_dates[0]
    line = _showtimes_line(shows, first) if shows else None
    if line is None:
        text += f"\nShows on: {format_show_dates(status.show_dates)}"
        return text
    low = _cheapest(s for s in shows if s.start[:10] == first and s.available)
    if low is not None:
        line += f" · from ₹{low}"
    text += f"\n{line}"
    if len(status.show_dates) > 1:
        text += f"\nAlso showing: {format_show_dates(status.show_dates[1:])}"
    return text


def _short_name(name: str, limit: int = MAX_THEATRE_NAME_LEN) -> str:
    return name if len(name) <= limit else name[: limit - 1].rstrip() + "…"


def format_theatre_names(theatres: Sequence[Theatre], limit: int = MAX_THEATRES_NAMED) -> str:
    """'A, B, C +2 more', each name shortened, HTML-escaped."""
    shown = ", ".join(html.escape(_short_name(t.name or t.code)) for t in theatres[:limit])
    if len(theatres) > limit:
        shown += f" +{len(theatres) - limit} more"
    return shown


def _theatres_header(movie: Movie, city: City, provider_display: str) -> str:
    return (
        f"🎟 Bookings are open for <b>{html.escape(movie.title)}</b> at your theatres "
        f"in {html.escape(city.name)} on {html.escape(provider_display)}:"
    )


def format_theatres_open_alert(
    movie: Movie, city: City, provider_display: str, venues: Sequence[VenueShows]
) -> str:
    """Final alert for a user with favourites: one line per favourite that is open."""
    lines = [_theatres_header(movie, city, provider_display)]
    for venue in venues:
        detail = [
            line for day in list(venue.dates)[:MAX_DATES_DETAILED]
            if (line := _showtimes_line(venue.shows, day, indent="   ")) is not None
        ]
        line = f"• {html.escape(venue.theatre.name or venue.theatre.code)}"
        if venue.dates and len(detail) != len(venue.dates):
            line += f": {format_show_dates(venue.dates)}"
        lines.append(line)
        lines.extend(detail)
    return "\n".join(lines)


def format_theatre_rules_alert(
    movie: Movie, city: City, provider_display: str,
    items: Sequence[tuple[FavouriteTheatre, Sequence[Show]]],
) -> str:
    """"Open at your theatres": each newly matching favourite, with the clock times of the
    shows that matched its rule, and the rule itself."""
    lines = [_theatres_header(movie, city, provider_display)]
    for fav, shows in items:
        dates = _show_dates(shows)
        detail = [
            line for day in dates[:MAX_DATES_DETAILED]
            if (line := _showtimes_line(shows, day, indent="   ")) is not None
        ]
        line = f"• {html.escape(fav.theatre.name or fav.theatre.code)}"
        # The detail lines name their own dates, so only summarise when they don't cover them all.
        if dates and len(detail) != len(dates):
            line += f": {format_show_dates(dates)}"
        if fav.formats:
            line += f" · {html.escape(' / '.join(fav.formats))}"
        if fav.max_price is not None:
            line += f" · tickets up to ₹{fav.max_price}"
        lines.append(line)
        lines.extend(detail)
    return "\n".join(lines)


def format_city_alert(movie: Movie, city: City, favourites: Sequence[Theatre]) -> str:
    """The one-off "open in your city, not yet at your theatres" heads-up."""
    text = (
        f"Bookings opened for <b>{html.escape(movie.title)}</b> in {html.escape(city.name)}, "
        "but not yet at your theatres. I'll message you when one of them opens."
    )
    if favourites:
        text += f"\nNot yet at: {format_theatre_names(favourites)}"
    return text


def format_final_alert(
    movie: Movie, city: City, provider_display: str, status: BookingStatus,
    venues: Sequence[VenueShows] = (),
) -> str:
    """The final alert: per-theatre if favourites matched, else the plain city-wide one."""
    if venues:
        return format_theatres_open_alert(movie, city, provider_display, venues)
    return format_open_alert(movie, city, provider_display, status)


def booking_url(movie: Movie, status: BookingStatus) -> str | None:
    """Where to send the user: the provider's booking link, else the movie page."""
    return status.url or movie.url


def _fav_name(fav: FavouriteTheatre) -> str:
    return html.escape(_short_name(fav.theatre.name or fav.theatre.code))


def format_watch_line(movie: Movie, city: City, plan: Plan, has_favourites: bool) -> str:
    """One /check line for a checked watch, e.g. "<b>Title</b>: open at Miraj, Broadway"."""
    title = f"<b>{html.escape(movie.title)}</b>"
    if plan.state == "not_open":
        return f"{title}: not open yet"
    if plan.state == "open_theatres":
        names = [
            _fav_name(f) + (f" (up to ₹{f.max_price})" if f.max_price is not None else "")
            for f in plan.open_at
        ]
        shown = ", ".join(names[:MAX_THEATRES_NAMED])
        if len(names) > MAX_THEATRES_NAMED:
            shown += f" +{len(names) - MAX_THEATRES_NAMED} more"
        return f"{title}: open at {shown}"
    if plan.state == "waiting_show":
        parts = []
        for fav in plan.waiting:
            part = (
                f"{_fav_name(fav)} has shows; I'll alert you "
                f"{fav.before_show_minutes} min before each one"
            )
            if fav.max_price is not None:
                part += f" with tickets up to ₹{fav.max_price}"
            parts.append(part)
        return f"{title}: " + "; ".join(parts)
    if has_favourites:
        return f"{title}: open in {html.escape(city.name)}, not at your theatres yet"
    return f"{title}: open in {html.escape(city.name)}"


# --- poller -------------------------------------------------------------------------------


@dataclass
class CycleSummary:
    checked: int = 0  # check_booking calls made
    opened: int = 0  # targets found open
    notified: int = 0  # watches that ended (marked notified)
    city_alerts: int = 0  # watches sent the "open in your city, not at your theatres" alert
    errors: int = 0  # check_booking calls (or other steps) that raised
    skipped: int = 0  # targets whose provider isn't configured
    overlapped: bool = False  # True if this call did nothing because a cycle was running
    theatre_alerts: int = 0  # "open at your theatres" messages sent
    show_alerts: int = 0  # per-show "N min before" messages sent
    held: int = 0  # messages withheld by a chat's quiet hours, to be sent after they end


@dataclass(frozen=True)
class WatchStatus:
    """Result of Poller.check_now for one watch, used for the /check and /watch replies.

    state:
      not_open       no shows in the city yet
      open_city      open in the city; the user has no favourites (final alert was sent),
                     or none of their favourites has a matching show yet
      open_theatres  at least one favourite has matching shows ("open" alert sent now or before)
      waiting_show   only "N min before" favourites match; per-show alerts will follow
      error          the provider check failed
      gone           the watch no longer exists
    """

    watch_id: int
    state: Literal["not_open", "open_city", "open_theatres", "waiting_show", "error", "gone"]
    line: str  # one HTML line for /check, e.g. "<b>Title</b>: open at Miraj, Broadway"
    alerts_sent: int = 0  # alerts this call sent through notify


@dataclass
class _ProviderCycle:
    checks: int = 0
    errors: int = 0
    last_error: str = ""
    blocked: bool = False  # a failure was the provider's bot protection (ProviderBlocked)


TargetKey = tuple[str, str, str]  # (provider, city code, movie id)
# Each watch with its favourites resolved for the watch's movie (FavouriteTheatre.for_movie).
Rules = list[tuple[Watch, list[FavouriteTheatre]]]


def _target_key(target: Target) -> TargetKey:
    return (target.provider, target.city.code, target.movie.id)


def _merge_status(
    old: BookingStatus, new: BookingStatus, codes: Collection[str], dates: Collection[str]
) -> BookingStatus:
    """`old` with the shows of `codes` replaced by what `new` reported, for every date `new`
    covered (the requested `dates`, plus any other date it returned shows for)."""
    codes = set(codes)
    fresh: dict[str, VenueShows] = {}
    for venue in new.venues:
        if venue.theatre.code in codes:
            fresh.setdefault(venue.theatre.code, venue)
    covered = set(dates) | {s.start[:10] for v in fresh.values() for s in v.shows}
    venues: list[VenueShows] = []
    for venue in old.venues:
        code = venue.theatre.code
        if code not in codes:
            venues.append(venue)
            continue
        update = fresh.pop(code, None)
        shows = [s for s in venue.shows if s.start[:10] not in covered]
        shows += update.shows if update else ()
        shows.sort(key=lambda s: s.start)
        venue_dates = {d for d in venue.dates if d not in covered}
        venue_dates |= set(update.dates if update else ())
        venue_dates |= {s.start[:10] for s in shows}
        venues.append(
            VenueShows(
                update.theatre if update else venue.theatre,
                tuple(sorted(venue_dates)),
                tuple(shows),
            )
        )
    venues.extend(fresh.values())
    return replace(old, venues=tuple(venues))


@dataclass
class Poller:
    store: Store
    providers: Mapping[str, Provider]
    notify: Notify
    admin_alert: AdminAlert
    delay_range: tuple[float, float] = DEFAULT_DELAY_RANGE
    failure_threshold: int = FAILURE_ALERT_THRESHOLD
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    window_interval: float = DEFAULT_WINDOW_INTERVAL  # seconds between run_window_once calls
    clock: Callable[[], datetime] = _utc_now  # aware "now"
    # Whether a chat may get alerts (the admin can block chats or make the bot private).
    # The main cycle and window pass skip other chats' watches; check_now doesn't use it.
    can_notify: Callable[[int], bool] = _always_true

    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _window_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _target_locks: dict[TargetKey, asyncio.Lock] = field(default_factory=dict, init=False, repr=False)
    _cache: dict[TargetKey, BookingStatus] = field(default_factory=dict, init=False, repr=False)
    _failures: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _alerted: set[str] = field(default_factory=set, init=False, repr=False)

    # --- entry points ----------------------------------------------------------------------

    async def run_once(self) -> CycleSummary:
        """One pass over every pending target. Skips if the previous pass is still running."""
        if self._lock.locked():
            log.info("Previous poll cycle still running; skipping this one")
            return CycleSummary(overlapped=True)
        async with self._lock:
            return await self._run()

    async def run_window_once(self) -> CycleSummary:
        """Near-showtime pass, run every few minutes (config.window_check_minutes).

        Only for favourites with a "N minutes before each show" rule, and only for targets
        where a known show at such a theatre is inside its alert window now or within the
        next pass. Skips if the previous window pass is still running."""
        if self._window_lock.locked():
            log.info("Previous window pass still running; skipping this one")
            return CycleSummary(overlapped=True)
        async with self._window_lock:
            return await self._run_window()

    async def check_now(self, watch_ids: Sequence[int]) -> list[WatchStatus]:
        """Check these watches immediately, for /check and right after a /watch pick.

        Uses exactly the same evaluate/send/record logic as the poll cycle, so any alert
        that is due gets sent through `notify` now and is not repeated later. Returns one
        WatchStatus per id, in order. Never raises for one watch's failure."""
        ids = list(watch_ids)
        try:
            results = await self._check_now(ids)
        except Exception:
            log.exception("check_now failed for %s", ids)
            results = {}
        return [
            results.get(wid) or WatchStatus(wid, "error", "couldn't check just now")
            for wid in ids
        ]

    # --- main cycle ------------------------------------------------------------------------

    async def _run(self) -> CycleSummary:
        summary = CycleSummary()
        try:
            targets = self.store.pending_targets()
        except Exception:
            log.exception("Could not load pending targets")
            summary.errors += 1
            return summary
        self._prune({_target_key(t) for t in targets})

        per_provider: dict[str, _ProviderCycle] = {}
        allowed = self._chat_filter()
        first_call = True
        for target in targets:
            provider = self.providers.get(target.provider)
            if provider is None:
                log.warning(
                    "Skipping %r in %s: unknown provider %r",
                    target.movie.title, target.city.name, target.provider,
                )
                summary.skipped += 1
                continue
            try:
                prepared = self._prepare_target(target, allowed)
            except Exception:
                log.exception("Unexpected error handling target %r", target)
                summary.errors += 1
                continue
            if prepared is None:
                log.debug(
                    "Skipping %r in %s: every watching chat is blocked",
                    target.movie.title, target.city.name,
                )
                continue
            if not first_call:
                await self._polite_pause()
            first_call = False
            stats = per_provider.setdefault(target.provider, _ProviderCycle())
            try:
                await self._check_target(*prepared, provider, summary, stats, allowed)
            except Exception:  # never let one target kill the cycle
                log.exception("Unexpected error handling target %r", target)
                summary.errors += 1

        for name, stats in per_provider.items():
            await self._update_health(name, stats)
        return summary

    def _prune(self, live: set[TargetKey]) -> None:
        """Forget cached statuses of targets nobody watches any more. Target locks are kept:
        dropping one while a waiter is being woken could let two passes in at once."""
        for key in [k for k in self._cache if k not in live]:
            del self._cache[key]

    async def _polite_pause(self) -> None:
        low, high = self.delay_range
        if high > 0:
            await self.sleep(random.uniform(low, high))

    def _chat_filter(self) -> Callable[[int], bool]:
        """can_notify for one pass: asked at most once per chat; an exception counts as False."""
        answers: dict[int, bool] = {}

        def allowed(chat_id: int) -> bool:
            if chat_id not in answers:
                try:
                    answers[chat_id] = bool(self.can_notify(chat_id))
                except Exception:
                    log.warning("can_notify failed for chat %s; skipping it this pass",
                                chat_id, exc_info=True)
                    answers[chat_id] = False
            return answers[chat_id]

        return allowed

    def _prepare_target(
        self, target: Target, allowed: Callable[[int], bool]
    ) -> tuple[Target, Rules, dict[int, set[tuple[str, str]]]] | None:
        """(target, rules, sent) as this pass checks it, or None to skip the target.

        Watches of chats that fail `allowed` are left out of the rules, and theatres only they
        favour are left out of target.theatres. None when every loaded watch was left out."""
        rules, sent = self._load_rules(target.watch_ids)
        kept = [(w, favs) for w, favs in rules if allowed(w.chat_id)]
        if len(kept) == len(rules):
            return target, rules, sent
        if not kept:
            return None
        wanted = {f.theatre.code for _, favs in kept for f in favs}
        unwanted = {
            f.theatre.code for w, favs in rules if not allowed(w.chat_id) for f in favs
        } - wanted
        theatres = tuple(c for c in target.theatres if c not in unwanted)
        return replace(target, theatres=theatres), kept, sent

    async def _check_target(
        self, target: Target, rules: Rules, sent: Mapping[int, Collection[tuple[str, str]]],
        provider: Provider, summary: CycleSummary, stats: _ProviderCycle,
        allowed: Callable[[int], bool],
    ) -> None:
        all_dates, dates = self._check_params(target, rules, sent, self.clock())
        status = await self._fetch(
            provider, target, summary, stats,
            theatres=target.theatres, all_dates=all_dates, dates=dates,
        )
        if status is None:
            return
        self._cache[_target_key(target)] = status
        if not status.open:
            log.debug("Not open: %r in %s (%s)", target.movie.title, target.city.name, status.detail)
            return
        summary.opened += 1
        log.info("Bookings open: %r in %s on %s", target.movie.title, target.city.name, provider.name)
        await self._apply(
            target, status, target.theatres, target.watch_ids,
            shows_only=False, summary=summary, provider_display=provider.display_name,
            allowed=allowed,
        )

    def _load_rules(
        self, watch_ids: Iterable[int], include_notified: bool = False
    ) -> tuple[Rules, dict[int, set[tuple[str, str]]]]:
        """Watches with their favourites, and their sent theatre alerts. Read-only, best effort:
        a watch that can't be loaded is left out; unreadable sent keys count as none sent."""
        rules: Rules = []
        for wid in watch_ids:
            try:
                watch = self.store.get_watch(wid)
                if watch is None or (watch.notified_at is not None and not include_notified):
                    continue
                favourites = self._favourites_for(watch)
            except Exception:
                log.exception("Could not load watch %s or its favourites", wid)
                continue
            rules.append((watch, favourites))
        sent: dict[int, set[tuple[str, str]]] = {}
        if rules:
            try:
                sent = self.store.sent_theatre_alerts([w.id for w, _ in rules])
            except Exception:
                log.exception("Could not load sent theatre alerts")
        return rules, sent

    def _check_params(
        self, target: Target, rules: Rules, sent: Mapping[int, Collection[tuple[str, str]]],
        now: datetime,
    ) -> tuple[bool, tuple[str, ...]]:
        """(all_dates, dates) for the main cycle's check_booking call.

        all_dates: some open-rule favourite with a price limit for the target's movie (its own
        budget, else the theatre default; `rules` are resolved per movie) hasn't had its "open"
        alert, so a theatre seen on the first date isn't enough to know whether it matches.
        dates: when a per-show window may reach past midnight, also today + that date."""
        requested = set(target.theatres)
        all_dates = False
        max_minutes: int | None = None
        for watch, favourites in rules:
            for fav in favourites:
                code = fav.theatre.code
                if code not in requested:
                    continue
                if fav.before_show_minutes is not None:
                    max_minutes = max(max_minutes or 0, fav.before_show_minutes)
                elif fav.max_price is not None and (code, OPEN_KEY) not in sent.get(watch.id, ()):
                    all_dates = True
        dates: tuple[str, ...] = ()
        if max_minutes is not None:
            tz = _status_tz(self._cache.get(_target_key(target)))
            if tz is not None:
                dates = _lookahead_dates(now, tz, max_minutes + LOOKAHEAD_SLACK_MINUTES)
        return all_dates, dates

    async def _fetch(
        self, provider: Provider, target: Target, summary: CycleSummary | None,
        stats: _ProviderCycle | None, **params,
    ) -> BookingStatus | None:
        """check_booking, with errors logged and counted. None if it failed."""
        if summary is not None:
            summary.checked += 1
        if stats is not None:
            stats.checks += 1
        try:
            return await provider.check_booking(target.movie, target.city, **params)
        except Exception as exc:
            if summary is not None:
                summary.errors += 1
            if stats is not None:
                stats.errors += 1
                stats.last_error = f"{type(exc).__name__}: {exc}"
                stats.blocked = stats.blocked or isinstance(exc, ProviderBlocked)
            if isinstance(exc, ProviderError):
                log.warning(
                    "%s check failed for %r in %s: %s",
                    provider.name, target.movie.title, target.city.name, exc,
                )
            else:
                log.exception(
                    "%s check crashed for %r in %s", provider.name, target.movie.title, target.city.name
                )
            return None

    def _favourites_for(self, watch: Watch) -> list[FavouriteTheatre]:
        """The watch owner's favourites as they apply to the watch's movie: each max_price is
        that movie's own budget if it has one, else the theatre default. Every decision the
        poller makes about a watch (evaluate, all_dates, window picks) goes through this."""
        favourites = self.store.list_favourites(watch.chat_id, watch.provider, watch.city.code)
        return [f.for_movie(watch.movie.id) for f in favourites]

    # --- evaluate + send + record ----------------------------------------------------------

    async def _apply(
        self, target: Target, status: BookingStatus, checked: Collection[str],
        watch_ids: Iterable[int], *, shows_only: bool, summary: CycleSummary,
        provider_display: str, allowed: Callable[[int], bool] | None = None,
        respect_quiet: bool = True,
    ) -> dict[int, tuple[Plan, int, bool] | None]:
        """Evaluate and send for these watches under the target's lock.

        Returns per watch id: (plan, alerts sent, has favourites), None if the watch is gone.
        Watches that failed to load, and watches whose chat fails `allowed`, are absent.
        Already-notified watches are evaluated but sent nothing."""
        key = _target_key(target)
        lock = self._target_locks.setdefault(key, asyncio.Lock())
        out: dict[int, tuple[Plan, int, bool] | None] = {}
        watch_ids = list(watch_ids)
        async with lock:
            # Re-read inside the lock: another pass may have just sent and recorded.
            sent_all = self.store.sent_theatre_alerts(watch_ids)
            now = self.clock()
            for wid in watch_ids:
                try:
                    watch = self.store.get_watch(wid)
                    if watch is None:
                        out[wid] = None
                        continue
                    if allowed is not None and not allowed(watch.chat_id):
                        continue
                    # Read at check time, so changing a favourite affects existing watches.
                    favourites = self._favourites_for(watch)
                    plan = evaluate(
                        status, favourites, sent_all.get(wid, set()),
                        watch.city_notified_at is not None, checked, now,
                        movie=watch.movie, city=watch.city, provider_display=provider_display,
                        shows_only=shows_only,
                    )
                except Exception:
                    log.exception("Could not evaluate watch %s", wid)
                    continue
                sent = 0
                if watch.notified_at is None:  # else: ended since the targets were loaded
                    sent = await self._execute(watch, plan, summary, respect_quiet)
                out[wid] = (plan, sent, bool(favourites))
        return out

    def _quiet_window(self, chat_id: int) -> tuple[int, int] | None:
        """This chat's quiet hours, or None. Never raises: a database hiccup must not hold an
        alert back, so an unreadable setting counts as "no quiet hours"."""
        try:
            return self.store.get_quiet_hours(chat_id)
        except Exception:
            log.warning("Could not read quiet hours for chat %s", chat_id, exc_info=True)
            return None

    async def _execute(
        self, watch: Watch, plan: Plan, summary: CycleSummary, respect_quiet: bool = True
    ) -> int:
        """Send the plan's messages; record each one's keys and marks only after it was sent.

        Inside the chat's quiet hours, the alerts in QUIET_KINDS are skipped and nothing is
        recorded for them, so the next cycle after the window ends plans and sends them again.
        `respect_quiet=False` for /check and /watch: the user asked just now.
        """
        quiet = self._quiet_window(watch.chat_id) if respect_quiet else None
        now = self.clock()
        sent = 0
        held = False
        for msg in plan.messages:
            if msg.kind in QUIET_KINDS and in_quiet_hours(quiet, now):
                held = True
                summary.held += 1
                log.info(
                    "Holding the %s alert for watch %s until chat %s's quiet hours end",
                    msg.kind, watch.id, watch.chat_id,
                )
                continue
            try:
                await self.notify(watch.chat_id, msg.text, msg.url)
            except Exception:
                log.exception("Failed to notify chat %s for watch %s", watch.chat_id, watch.id)
                continue
            sent += 1
            if msg.kind == CITY_ALERT:
                summary.city_alerts += 1
            elif msg.kind == THEATRES_ALERT:
                summary.theatre_alerts += 1
            elif msg.kind == SHOW_ALERT:
                summary.show_alerts += 1
            try:
                if msg.record:
                    self.store.record_theatre_alerts(watch.id, msg.record)
                if msg.mark_city_notified:
                    self.store.mark_city_notified([watch.id])
                if msg.mark_notified:
                    self.store.mark_notified([watch.id])
                    summary.notified += 1
            except Exception:
                log.exception("Sent an alert for watch %s but could not record it", watch.id)
        # Never end a watch that still owes a held alert: marking it notified would drop the
        # alert for good. evaluate() doesn't currently plan both at once, but the cost of being
        # wrong here is a silently lost alert, so don't rely on that.
        if plan.mark_notified and not held:
            try:
                self.store.mark_notified([watch.id])
                summary.notified += 1
            except Exception:
                log.exception("Could not mark watch %s notified", watch.id)
        return sent

    # --- window pass -----------------------------------------------------------------------

    async def _run_window(self) -> CycleSummary:
        summary = CycleSummary()
        try:
            targets = self.store.pending_targets()
        except Exception:
            log.exception("Could not load pending targets")
            summary.errors += 1
            return summary

        per_provider: dict[str, _ProviderCycle] = {}
        allowed = self._chat_filter()
        first_call = True
        for target in targets:
            key = _target_key(target)
            cached = self._cache.get(key)
            provider = self.providers.get(target.provider)
            if cached is None or not cached.open or provider is None:
                continue  # the main cycle hasn't seen it open yet
            try:
                pick = self._window_pick(target, cached, self.clock(), allowed)
                if pick is None:
                    continue
                codes, dates, watch_ids = pick
                if not first_call:
                    await self._polite_pause()
                first_call = False
                stats = per_provider.setdefault(target.provider, _ProviderCycle())
                status = await self._fetch(
                    provider, target, summary, stats, theatres=codes, dates=dates
                )
                if status is None:
                    continue
                self._cache[key] = _merge_status(self._cache.get(key, cached), status, codes, dates)
                if not status.open:
                    continue
                await self._apply(
                    target, status, codes, watch_ids,
                    shows_only=True, summary=summary, provider_display=provider.display_name,
                    allowed=allowed,
                )
            except Exception:
                log.exception("Unexpected error in window pass for target %r", target)
                summary.errors += 1

        for name, stats in per_provider.items():
            await self._update_health(name, stats)
        return summary

    def _window_pick(
        self, target: Target, cached: BookingStatus, now: datetime,
        allowed: Callable[[int], bool] | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], list[int]] | None:
        """(theatre codes, ISO dates, watch ids) worth a near-showtime check, or None.

        A known show at a per-show favourite qualifies when its window opens before the next
        pass (start - N <= now + window_interval), it hasn't ended, and some user with that
        favourite hasn't had its alert. Availability isn't required (tickets may be released
        any moment, which is what the pass is for), but a show whose price bands are all
        over that watch's limit for the movie is skipped. Watches whose chat fails `allowed`
        are left out."""
        rules, sent = self._load_rules(target.watch_ids)
        requested = set(target.theatres)
        venues: dict[str, VenueShows] = {}
        for venue in cached.venues:
            venues.setdefault(venue.theatre.code, venue)
        horizon = now + timedelta(seconds=self.window_interval)
        codes: set[str] = set()
        dates: set[str] = set()
        watch_ids: list[int] = []
        for watch, favourites in rules:
            if allowed is not None and not allowed(watch.chat_id):
                continue
            wanted = False
            for fav in favourites:
                code = fav.theatre.code
                if fav.before_show_minutes is None or code not in requested or code not in venues:
                    continue
                for show in venues[code].shows:
                    start = _parse_time(show.start)
                    if start is None or (code, show.start) in sent.get(watch.id, ()):
                        continue
                    if not price_ok(show, fav.max_price):
                        continue  # every band is over the limit; it won't become a match
                    if start - timedelta(minutes=fav.before_show_minutes) <= horizon and now < _show_end(show, start):
                        codes.add(code)
                        dates.add(start.date().isoformat())
                        wanted = True
            if wanted:
                watch_ids.append(watch.id)
        if not watch_ids:
            return None
        return tuple(sorted(codes)), tuple(sorted(dates)), watch_ids

    # --- check_now -------------------------------------------------------------------------

    async def _check_now(self, ids: list[int]) -> dict[int, WatchStatus]:
        results: dict[int, WatchStatus] = {}
        groups: dict[TargetKey, list[Watch]] = {}
        for wid in dict.fromkeys(ids):
            try:
                watch = self.store.get_watch(wid)
            except Exception:
                log.exception("Could not load watch %s", wid)
                continue
            if watch is None:
                results[wid] = WatchStatus(wid, "gone", "that watch no longer exists")
                continue
            groups.setdefault((watch.provider, watch.city.code, watch.movie.id), []).append(watch)

        first_call = True
        for watches in groups.values():
            provider = self.providers.get(watches[0].provider)
            if provider is None:
                for w in watches:
                    results[w.id] = WatchStatus(
                        w.id, "error",
                        f"<b>{html.escape(w.movie.title)}</b>: "
                        f"{html.escape(w.provider)} isn't available",
                    )
                continue
            if not first_call:
                await self._polite_pause()
            first_call = False
            try:
                results.update(await self._check_group(provider, watches))
            except Exception:
                log.exception("check_now failed for watches %s", [w.id for w in watches])
                for w in watches:
                    results[w.id] = self._error_status(w, provider)
        return results

    @staticmethod
    def _error_status(watch: Watch, provider: Provider) -> WatchStatus:
        return WatchStatus(
            watch.id, "error",
            f"<b>{html.escape(watch.movie.title)}</b>: "
            f"couldn't check {html.escape(provider.display_name)} just now",
        )

    async def _check_group(self, provider: Provider, watches: list[Watch]) -> dict[int, WatchStatus]:
        """One check for watches sharing a (provider, city, movie), with the main cycle's params."""
        ids = [w.id for w in watches]
        rules, sent = self._load_rules(ids, include_notified=True)
        codes = tuple(sorted({f.theatre.code for _, favs in rules for f in favs}))
        first = watches[0]
        target = Target(first.provider, first.city, first.movie, tuple(ids), codes)
        all_dates, dates = self._check_params(target, rules, sent, self.clock())
        # No summary/stats: /check failures don't count toward admin alerts.
        status = await self._fetch(
            provider, target, None, None, theatres=codes, all_dates=all_dates, dates=dates
        )
        if status is None:
            return {w.id: self._error_status(w, provider) for w in watches}
        # Lets the window pass start before the first main cycle (e.g. right after /watch).
        # Only these watches' theatres were asked about, so merge rather than replace: other
        # users of the same target keep their cached shows.
        key = _target_key(target)
        cached = self._cache.get(key)
        if cached is None or not cached.open or not status.open:
            self._cache[key] = status
        else:
            self._cache[key] = _merge_status(cached, status, codes, dates)

        title = {w.id: w for w in watches}
        if not status.open:
            return {
                w.id: WatchStatus(w.id, "not_open", f"<b>{html.escape(w.movie.title)}</b>: not open yet")
                for w in watches
            }
        outcome = await self._apply(
            target, status, codes, ids,
            shows_only=False, summary=CycleSummary(), provider_display=provider.display_name,
            # /check and the /watch pick: the user is asking right now, so quiet hours, which
            # exist to stop the bot waking them unprompted, don't apply.
            respect_quiet=False,
        )
        results: dict[int, WatchStatus] = {}
        for wid in ids:
            if wid not in outcome:
                results[wid] = self._error_status(title[wid], provider)
                continue
            entry = outcome[wid]
            if entry is None:
                results[wid] = WatchStatus(wid, "gone", "that watch no longer exists")
                continue
            plan, sent_count, has_favourites = entry
            w = title[wid]
            results[wid] = WatchStatus(
                wid, plan.state, format_watch_line(w.movie, w.city, plan, has_favourites), sent_count
            )
        return results

    # --- provider health -------------------------------------------------------------------

    async def _update_health(self, name: str, stats: _ProviderCycle) -> None:
        """A pass with any failed check counts as failing for that provider. The main cycle
        and the window pass share the streak."""
        display = getattr(self.providers.get(name), "display_name", name)
        if stats.errors:
            count = self._failures.get(name, 0) + 1
            self._failures[name] = count
            if count >= self.failure_threshold and name not in self._alerted:
                text = (
                    f"⚠️ {html.escape(display)} checks have failed {count} cycles in a row "
                    f"({stats.errors} of {stats.checks} failed in the last one).\n"
                    f"Last error: <code>{html.escape(stats.last_error[:300])}</code>"
                )
                if stats.blocked:
                    text += (
                        f"\n{html.escape(display)}'s bot protection is refusing this server. "
                        "That's common on cloud servers (datacenter IP addresses); the same bot "
                        "usually works from a home connection. Checking less often (/settings) "
                        "can help if the block is about request rate."
                    )
                # Claim before awaiting, so an overlapping pass can't send it twice.
                self._alerted.add(name)
                if not await self._send_admin(text):
                    self._alerted.discard(name)
            return

        self._failures[name] = 0
        if name in self._alerted:
            self._alerted.discard(name)
            if not await self._send_admin(f"✅ {html.escape(display)} checks are working again."):
                self._alerted.add(name)

    async def _send_admin(self, text: str) -> bool:
        try:
            await self.admin_alert(text)
        except Exception:
            log.exception("Failed to send admin alert")
            return False
        return True
