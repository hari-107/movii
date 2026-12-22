"""Telegram front end: commands, inline-keyboard callbacks, and the poller jobs."""

from __future__ import annotations

import dataclasses
import html
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    AIORateLimiter,
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    TypeHandler,
    filters,
)

from moviebot import access
from moviebot.config import Config
from moviebot.models import (
    SCREEN_FORMATS,
    City, CityMovies, CommandOverride, FavouriteTheatre, Movie, Theatre, UserRecord, Watch,
)
from moviebot.poller import CycleSummary, Poller, WatchStatus, format_iso_date
from moviebot.providers import build_providers
from moviebot.providers.base import Provider, ProviderBlocked, ProviderError
from moviebot.storage import Store

log = logging.getLogger(__name__)

DEFAULT_PROVIDER = "bookmyshow"
MAX_CHOICES = 8  # buttons per pick list
PENDING_TTL_SECONDS = 15 * 60  # how long a search result keyboard stays usable
MAX_PENDING_PER_CHAT = 5
MAX_QUERY_LEN = 100
MAX_LABEL_LEN = 60
CALLBACK_DATA_LIMIT = 64  # bytes, Telegram's limit
MESSAGE_SPLIT_LIMIT = 3500  # characters per message for long lists (Telegram's cap is 4096)
FIRST_POLL_DELAY_SECONDS = 15
FIRST_WINDOW_DELAY_SECONDS = 60
# After the admin changes an interval in /settings, the job restarts this soon.
CHANGED_POLL_DELAY_SECONDS = 15
CHANGED_WINDOW_DELAY_SECONDS = 5
POLL_JOB = "booking-poller"
WINDOW_JOB = "show-time-poller"

# callback data kinds
CB_CITY = "c"  # c:<token>:<index>
CB_WATCH = "w"  # w:<token>:<index>
CB_REMOVE = "rm"  # rm:<watch_id>
CB_THEATRE = "t"  # t:<token>:<index>, add a favourite theatre
CB_RULE = "r"  # r:<token>:<index>:<action>[:<movie>][:<choice>], a favourite's rule buttons
CB_MOVIE_BUDGET = "mb"  # mb:<token>, "₹ Different budget per theatre" after a /watch pick
CB_WATCH_PRICE = "wp"  # wp:<token>:<choice>, the budget asked right after a /watch pick
CB_QUIET = "q"  # q:<index into QUIET_PRESETS>, a /quiet preset
# Admin buttons (access.ADMIN_CALLBACK_PREFIXES; only the admin may press them)
CB_USERS = "au"  # au:<token>:<index>:<a|b|r> allow/block/reset a user; au:<token>:<page>:p pages
CB_COMMANDS = "ac"  # ac:<token>:<index>:<h|a|r> hide/admin-only/reset a command; ac:<token>:0:x all
CB_SETTINGS = "as"  # as:<setting index>:<choice index|d>, as:mode:<o|p>
CB_ACCESS_REQUEST = "ar"  # ar:<a|b>:<chat_id>, the admin's answer to an access request

# CB_RULE actions
# Movie indices point into the pending entry's "movies" list of (movie_id, title).
RULE_PRICE_MENU = "p"  # which movie? (or straight to the default menu when there are none)
RULE_DEFAULT_MENU = "d"  # the theatre default price menu
RULE_TIMING_MENU = "m"
RULE_SET_PRICE = "sp"  # + index into PRICE_CHOICES, the theatre default
RULE_SET_TIMING = "sm"  # + index into TIMING_CHOICES
RULE_MOVIE_MENU = "mm"  # + movie index
RULE_SET_MOVIE_PRICE = "sv"  # + movie index + index into MOVIE_PRICE_CHOICES
RULE_FORMAT_MENU = "f"
RULE_SET_FORMAT = "sf"  # + index into FORMAT_CHOICES, toggles that format
RULE_REMOVE = "x"
RULE_BACK = "b"
_RULE_SET_ACTIONS = (RULE_SET_PRICE, RULE_SET_TIMING, RULE_SET_FORMAT)  # + choice
_RULE_PLAIN_ACTIONS = (
    RULE_PRICE_MENU, RULE_DEFAULT_MENU, RULE_TIMING_MENU, RULE_FORMAT_MENU, RULE_REMOVE, RULE_BACK,
)
MAX_BUDGET_LINES = 5  # per-movie budget lines under one theatre in /theatres

# (button label, stored value). BookMyShow tags shows with ₹100-wide bands, so finer steps
# wouldn't change what matches.
PRICE_CHOICES: tuple[tuple[str, int | None], ...] = (
    ("Any price", None),
    *((f"₹{p}", p) for p in (100, 200, 300, 400, 500, 600)),
)
TIMING_CHOICES: tuple[tuple[str, int | None], ...] = (
    ("When bookings open", None),
    *((f"{m} min before", m) for m in (15, 30, 45, 60, 90)),
    ("2 h before", 120),
)
# The per-movie menu: index 0 clears the movie's own budget, the rest map to PRICE_CHOICES.
MOVIE_DEFAULT_CHOICE = 0
MOVIE_PRICE_CHOICES: tuple[tuple[str, int | None], ...] = (("Same as theatre default", None), *PRICE_CHOICES)
PRICE_NOTE = (
    "BookMyShow only shows price ranges, so ₹200 means shows with tickets in the "
    "₹101–200 range or cheaper."
)
# The format menu: index 0 means "any format" (clears the filter), the rest toggle
# models.SCREEN_FORMATS in order.
FORMAT_ANY_CHOICE = 0
FORMAT_CHOICES: tuple[str, ...] = ("Any format", *SCREEN_FORMATS)
FORMAT_NOTE = (
    "Matched against the screen name BookMyShow gives a show, so ATMOS also covers "
    "\"LASER ATMOS\" and \"4K DOLBY ATMOS\". A show it doesn't label still alerts you, so a "
    "missing label can't hide a booking from you."
)

PENDING_KEY = "pending"
EXPIRED_TEXT = "That list expired, search again."
WATCH_PRICE_EXPIRED_TEXT = (
    "That question expired, but you're still watching the movie. Give it a budget any time "
    "from /theatres."
)
THEATRES_EXPIRED_TEXT = "That list expired. Here is the current one."
STALE_BUTTON_TEXT = "That button is out of date. Use the command again."
NO_WATCHES_NOTE = "Use /watch to add movies; then you can give each its own budget here."
SET_CITY_FIRST_TEXT = "Set your city first with /city <i>name</i>."
DENIED_TEXT = "Sorry, this is a private bot."
ASKED_ADMIN_TEXT = "This is a private bot. I've asked the admin to let you in."
LET_IN_TEXT = "The admin let you in. /help shows what I can do."
UNKNOWN_COMMAND_TEXT = "I don't know that command. /help lists what I can do."
ADMIN_ONLY_TEXT = "That command is only for the bot's admin."
ADMIN_ONLY_BUTTON_TEXT = "That's only for the bot's admin."
LIST_EXPIRED_TEXT = "That list expired. Here is the current one."
NO_ADMIN_WARNING = (
    "ADMIN_CHAT_ID is not set, so admin commands are off. Send /start to the bot, copy your "
    "chat id from the 'started the bot' log line into .env, and restart."
)
ACCESS_REQUEST_INTERVAL = timedelta(hours=24)  # at most one access request per chat per this
PENDING_REQUEST_WINDOW = timedelta(days=7)  # /admin counts access requests this recent
USERS_PER_PAGE = 8
COMMAND_KEY = "command"  # chat_data: (update_id, canonical name) of the command gate let through
# Messages and edited messages that start with a bot command, like CommandHandler's default.
COMMAND_FILTER = filters.UpdateType.MESSAGES & filters.COMMAND


# --- runtime state ----------------------------------------------------------------------------


@dataclass
class BotState:
    config: Config
    store: Store | None = None
    providers: dict[str, Provider] = field(default_factory=dict)
    poller: Poller | None = None
    denied_told: set[int] = field(default_factory=set)  # chats already told they're not allowed
    # Cached admin state, loaded in post_init and refreshed after every admin change
    # (reload_access), so gate needn't query the database for each update.
    overrides: dict[str, CommandOverride] = field(default_factory=dict)
    mode: str = ""  # access.ACCESS_OPEN or ACCESS_PRIVATE
    allowed: set[int] = field(default_factory=set)
    blocked: set[int] = field(default_factory=set)

    def __post_init__(self) -> None:
        if not self.mode:
            self.mode = access.access_mode(None, self.config.allowed_chat_ids)


def reload_access(state: BotState) -> None:
    """Refresh the cached overrides, access mode and allowed/blocked sets from the store."""
    store = state.store
    if store is None:
        raise RuntimeError("Store not initialised")
    state.overrides = store.list_command_overrides()
    state.mode = access.access_mode(
        store.get_setting(access.ACCESS_MODE_KEY), state.config.allowed_chat_ids
    )
    state.allowed = store.user_ids_with_status(access.USER_ALLOWED)
    state.blocked = store.user_ids_with_status(access.USER_BLOCKED)


def is_admin(state: BotState, chat_id: int | None) -> bool:
    return chat_id is not None and chat_id == state.config.admin_chat_id


def chat_allowed(state: BotState, chat_id: int | None) -> bool:
    """access.can_use with the cached state."""
    return access.can_use(
        chat_id,
        admin_chat_id=state.config.admin_chat_id,
        mode=state.mode,
        env_allowed=state.config.allowed_chat_ids,
        allowed=state.allowed,
        blocked=state.blocked,
    )


def _state(context: ContextTypes.DEFAULT_TYPE) -> BotState:
    return context.bot_data["state"]


def _store(context: ContextTypes.DEFAULT_TYPE) -> Store:
    store = _state(context).store
    if store is None:
        raise RuntimeError("Store not initialised")
    return store


def provider_for_chat(state: BotState, chat_id: int) -> Provider:
    """The provider this chat searches with. Only the default exists today; a future
    /provider command would store a per-chat choice and return it here."""
    provider = state.providers.get(DEFAULT_PROVIDER)
    if provider is None:
        if not state.providers:
            raise RuntimeError("No providers configured")
        provider = next(iter(state.providers.values()))
    return provider


def provider_display(providers: Mapping[str, Provider], name: str) -> str:
    provider = providers.get(name)
    return provider.display_name if provider else name


# --- pure helpers (tested) --------------------------------------------------------------------


def encode_callback(kind: str, *parts: str | int) -> str:
    data = ":".join([kind, *(str(p) for p in parts)])
    if len(data.encode()) > CALLBACK_DATA_LIMIT:
        raise ValueError(f"callback data too long: {data!r}")
    return data


def decode_callback(data: str | None) -> tuple[str, list[str]] | None:
    if not data:
        return None
    kind, *parts = data.split(":")
    return kind, parts


def decode_pick(data: str | None, kind: str) -> tuple[str, int] | None:
    """'w:<token>:<index>' -> (token, index), or None if malformed or a different kind."""
    decoded = decode_callback(data)
    if decoded is None:
        return None
    got_kind, parts = decoded
    if got_kind != kind or len(parts) != 2 or not parts[1].isdigit():
        return None
    return parts[0], int(parts[1])


class RulePick(NamedTuple):
    token: str
    index: int  # into the pending list of favourites
    action: str  # one of the RULE_* actions
    choice: int | None = None  # index into PRICE_CHOICES / TIMING_CHOICES / MOVIE_PRICE_CHOICES
    movie: int | None = None  # index into the pending entry's movies, for the movie actions


def encode_rule(
    token: str, index: int, action: str, choice: int | None = None, movie: int | None = None
) -> str:
    """'r:<token>:<index>:<action>', then the movie index and the choice when given."""
    parts: list[str | int] = [token, index, action]
    if movie is not None:
        parts.append(movie)
    if choice is not None:
        parts.append(choice)
    return encode_callback(CB_RULE, *parts)


def decode_rule(data: str | None) -> RulePick | None:
    """'r:<token>:<index>:<action>[:<movie>][:<choice>]' -> RulePick, or None if malformed.
    Plain actions take no numbers, sp/sm a choice, mm a movie, sv a movie and a choice."""
    decoded = decode_callback(data)
    if decoded is None or decoded[0] != CB_RULE:
        return None
    parts = decoded[1]
    if len(parts) not in (3, 4, 5) or not parts[0] or not parts[1].isdigit():
        return None
    token, index, action, numbers = parts[0], int(parts[1]), parts[2], parts[3:]
    if not all(n.isdigit() for n in numbers):
        return None
    nums = [int(n) for n in numbers]
    if action in _RULE_PLAIN_ACTIONS and not nums:
        return RulePick(token, index, action)
    if action in _RULE_SET_ACTIONS and len(nums) == 1:
        return RulePick(token, index, action, choice=nums[0])
    if action == RULE_MOVIE_MENU and len(nums) == 1:
        return RulePick(token, index, action, movie=nums[0])
    if action == RULE_SET_MOVIE_PRICE and len(nums) == 2:
        return RulePick(token, index, action, choice=nums[1], movie=nums[0])
    return None


def new_token() -> str:
    return secrets.token_urlsafe(6)  # 8 chars, never contains ':'


def put_pending(
    store: MutableMapping[str, Any], kind: str, items: list[Any], now: float | None = None, **extra: Any
) -> str:
    """Remember a pick list in chat_data and return its token."""
    now = time.time() if now is None else now
    pending: dict[str, dict[str, Any]] = store.setdefault(PENDING_KEY, {})
    for token in [t for t, e in pending.items() if now - e["created"] > PENDING_TTL_SECONDS]:
        del pending[token]
    while len(pending) >= MAX_PENDING_PER_CHAT:
        del pending[min(pending, key=lambda t: pending[t]["created"])]
    token = new_token()
    pending[token] = {"kind": kind, "items": items, "created": now, **extra}
    return token


def get_pending(
    store: MutableMapping[str, Any], kind: str, token: str, now: float | None = None
) -> dict[str, Any] | None:
    """The pick list for `token`, or None if unknown, expired, or of another kind."""
    now = time.time() if now is None else now
    entry = store.get(PENDING_KEY, {}).get(token)
    if entry is None or entry["kind"] != kind or now - entry["created"] > PENDING_TTL_SECONDS:
        return None
    return entry


def drop_pending(store: MutableMapping[str, Any], token: str) -> None:
    store.get(PENDING_KEY, {}).pop(token, None)


def _truncate(text: str, limit: int = MAX_LABEL_LEN) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _join(parts: Sequence[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def split_messages(lines: Sequence[str], limit: int = MESSAGE_SPLIT_LIMIT) -> list[str]:
    """Join lines into as few messages as possible, each at most `limit` characters, without
    breaking a line. Blank lines at the start or end of a message are dropped."""
    messages: list[str] = []
    current: list[str] = []
    size = 0

    def flush() -> None:
        while current and not current[-1].strip():
            current.pop()
        if current:
            messages.append("\n".join(current))

    for line in lines:
        line = _truncate(line, limit)
        extra = len(line) + (1 if current else 0)
        if current and size + extra > limit:
            flush()
            current, size = [], 0
            extra = len(line)
        if not current and not line.strip():
            continue
        current.append(line)
        size += extra
    flush()
    return messages


def movie_label(movie: Movie) -> str:
    """Plain-text button label: 'Title (Language, 18 Dec 2026)'."""
    extras: list[str] = []
    if movie.language:
        extras.append(movie.language)
    if movie.release_date:
        extras.append(format_iso_date(movie.release_date, with_weekday=False, with_year=True))
    suffix = f" ({', '.join(extras)})" if extras else ""
    return _truncate(movie.title, max(MAX_LABEL_LEN - len(suffix), 20)) + suffix


def city_label(city: City) -> str:
    return _truncate(city.name)


def theatre_label(theatre: Theatre) -> str:
    return _truncate(theatre.name or theatre.code)


def watch_label(watch: Watch) -> str:
    return _truncate(f"{watch.movie.title} · {watch.city.name}")


def watch_line(watch: Watch, provider_name: str) -> str:
    return (
        f"• <b>{html.escape(watch.movie.title)}</b> in {html.escape(watch.city.name)} "
        f"on {html.escape(provider_name)}"
    )


def alert_payload(text: str, url: str | None) -> tuple[str, InlineKeyboardMarkup | None]:
    """URL button if the link is usable, otherwise append it as text."""
    if url and url.startswith(("https://", "http://")):
        return text, InlineKeyboardMarkup([[InlineKeyboardButton("🎟 Book tickets", url=url)]])
    if url:
        return f"{text}\n{html.escape(url)}", None
    return text, None


def provider_down_text(display_name: str, exc: Exception | None = None) -> str:
    name = html.escape(display_name)
    if isinstance(exc, ProviderBlocked):
        return (
            f"{name} is blocking requests from the server this bot runs on (bot protection), "
            "so I can't look that up right now. Try again later; if it keeps happening, "
            "tell the bot's admin."
        )
    return f"{name} isn't responding right now, try again in a bit."


def city_text(city: City) -> str:
    return html.escape(city.name)


def _fav_name(fav: FavouriteTheatre) -> str:
    return html.escape(theatre_label(fav.theatre))


def _duration(minutes: int) -> str:
    return f"{minutes // 60} h" if minutes >= 120 and minutes % 60 == 0 else f"{minutes} min"


def price_text(price: int | None) -> str:
    """Plain text: 'up to ₹200' or 'any price'."""
    return "any price" if price is None else f"up to ₹{price}"


# --- quiet hours ------------------------------------------------------------------------------
# Stored as (start, end) minutes from midnight in the provider's local time; see
# poller.in_quiet_hours. start > end crosses midnight.

QUIET_PRESETS: tuple[tuple[str, tuple[int, int] | None], ...] = (
    ("Off", None),
    ("10 PM – 8 AM", (22 * 60, 8 * 60)),
    ("11 PM – 7 AM", (23 * 60, 7 * 60)),
    ("Midnight – 6 AM", (0, 6 * 60)),
)
QUIET_USAGE_TEXT = (
    "Use /quiet <i>from</i> <i>to</i>, e.g. /quiet 22:00 08:00, or /quiet off. "
    "Times are 24-hour, in Indian time."
)
_QUIET_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):?([0-5]\d)$")


def parse_quiet_time(text: str) -> int | None:
    """'22:00', '2200' or '9:30' -> minutes from midnight; None if it isn't a time of day."""
    m = _QUIET_TIME_RE.match(text.strip())
    return int(m[1]) * 60 + int(m[2]) if m else None


def parse_quiet_args(args: Sequence[str]) -> tuple[int, int] | None:
    """['22:00', '08:00'] or ['22:00-08:00'] -> (1320, 480); None if it doesn't parse.

    A start equal to the end is returned as given, so the store's own error explains it
    rather than the generic usage text.
    """
    parts = [a for a in args if a.lower() != "to"]
    if len(parts) == 1:
        parts = [p for p in re.split(r"[-–—]", parts[0]) if p.strip()]
    if len(parts) != 2:
        return None
    start, end = parse_quiet_time(parts[0]), parse_quiet_time(parts[1])
    return None if start is None or end is None else (start, end)


def quiet_time_label(minutes: int) -> str:
    """960 -> '4:00 PM'."""
    hour, minute = divmod(minutes, 60)
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def quiet_window_label(window: tuple[int, int] | None) -> str:
    if window is None:
        return "off"
    return f"{quiet_time_label(window[0])} to {quiet_time_label(window[1])}"


def quiet_saved_text(window: tuple[int, int] | None) -> str:
    if window is None:
        return "Quiet hours are off. I'll message you as soon as bookings open, whatever the time."
    return (
        f"Quiet hours set: {quiet_window_label(window)} (Indian time). Alerts about bookings "
        "opening wait until they end; show-time alerts still come through."
    )


def quiet_view(
    window: tuple[int, int] | None, head: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    """The /quiet message: the window now, what it holds back, and the presets."""
    now = "off" if window is None else f"{quiet_window_label(window)} (Indian time)"
    lines = [
        *_head(head),
        "<b>Quiet hours</b>",
        f"Now: {now}.",
        "",
        "Alerts about bookings opening are held until the window ends, so a midnight opening "
        "reaches you in the morning instead. Per-show alerts (\"45 min before each show\") are "
        "never held: by morning the show has started.",
        "",
        "Set your own with /quiet <i>from</i> <i>to</i>, e.g. /quiet 22:00 08:00.",
    ]
    buttons = [
        InlineKeyboardButton(
            ("✓ " if preset == window else "") + label,
            callback_data=encode_callback(CB_QUIET, i),
        )
        for i, (label, preset) in enumerate(QUIET_PRESETS)
    ]
    return "\n".join(lines), InlineKeyboardMarkup([buttons[:2], buttons[2:]])


def watch_confirmation(
    title: str, city: City, favourites: Sequence[FavouriteTheatre], movie_id: str | None = None
) -> str:
    """Shown after a /watch pick when nothing is due yet: what will trigger an alert.
    `title` is plain text. With `movie_id`, each favourite shows that movie's own budget."""
    if movie_id is not None:
        favourites = [f.for_movie(movie_id) for f in favourites]
    movie = f"<b>{html.escape(title)}</b>"
    if not favourites:
        return f"I'll message you when bookings open for {movie} in {city_text(city)}."
    on_open = [f for f in favourites if f.before_show_minutes is None]
    per_show = [f for f in favourites if f.before_show_minutes is not None]
    parts: list[str] = []
    if on_open:
        names = _join([
            f"{_fav_name(f)} ({'any price' if f.max_price is None else f'up to ₹{f.max_price}'})"
            for f in on_open
        ])
        parts.append(f"when bookings open for {movie} at {names}")
    if per_show:
        clauses = [
            f"at {_fav_name(f)} "
            + ("with tickets available" if f.max_price is None else f"with tickets up to ₹{f.max_price}")
            + f" from {_duration(f.before_show_minutes)} before it starts"
            for f in per_show
        ]
        lead = "for each show" if on_open else f"for each show of {movie}"
        parts.append(f"{lead} " + ", and ".join(clauses))
    text = "I'll message you " + ", and ".join(parts) + "."
    if per_show:
        text += " Per-show alerts continue until you /remove the watch."
    return text


def check_failed_text(provider_name: str, city: City, favourites: Sequence[object]) -> str:
    where = "at your theatres" if favourites else f"in {city_text(city)}"
    return (
        f"I couldn't check {html.escape(provider_name)} just now; "
        f"I'll keep trying and message you when bookings open {where}."
    )


def _named_budgets(
    fav: FavouriteTheatre, titles: Mapping[str, str] | None
) -> list[tuple[str, int | None]]:
    """(title, price) for the favourite's per-movie budgets whose watch is known. With no
    `titles`, every budget counts (titled by movie id)."""
    if titles is None:
        return list(fav.movie_prices)
    return [(titles[mid], price) for mid, price in fav.movie_prices if mid in titles]


def favourites_summary(
    city: City, favourites: Sequence[FavouriteTheatre], titles: Mapping[str, str] | None = None
) -> str:
    """/list footer for a user with favourites: one compact line per theatre's default rule,
    plus how many movies have their own budget there. `titles`: movie id -> title."""
    lines = [f"<b>Your theatres in {city_text(city)}</b> (/theatres)"]
    for f in favourites:
        line = f"• {_fav_name(f)}: {html.escape(f.describe())}"
        count = len(_named_budgets(f, titles))
        if count:
            line += f" (+{count} movie budget{'' if count == 1 else 's'})"
        lines.append(line)
    return "\n".join(lines)


def city_change_note(old: City, favourites: Sequence[Theatre]) -> str:
    """Appended to the /city reply when the old city had favourites."""
    count = len(favourites)
    plural = "theatre is" if count == 1 else "theatres are"
    return (
        f"Your {count} favourite {plural} kept for {city_text(old)}. "
        "This city has its own list: /addtheatre <i>name</i>."
    )


def budget_lines(
    fav: FavouriteTheatre, titles: Mapping[str, str], cap: int = MAX_BUDGET_LINES
) -> list[str]:
    """Indented '· Title: up to ₹200' lines for a favourite's per-movie budgets, at most `cap`
    lines (the last one '+N more' when they don't fit). Budgets whose movie isn't in `titles`
    are skipped: their watch is gone."""
    named = _named_budgets(fav, titles)
    shown = named if len(named) <= cap else named[: cap - 1]
    lines = [f"   · {html.escape(_truncate(t, 40))}: {price_text(p)}" for t, p in shown]
    if len(shown) < len(named):
        lines.append(f"   · +{len(named) - len(shown)} more")
    return lines


def theatres_list_text(
    city: City, favourites: Sequence[FavouriteTheatre], titles: Mapping[str, str] | None = None
) -> str:
    """The /theatres list. `titles` (movie id -> title, from the user's watches) names the
    per-movie budgets listed under each theatre."""
    if not favourites:
        return (
            f"No favourite theatres in {city_text(city)}, so alerts fire when bookings open at "
            "any theatre there.\n"
            "Add one with /addtheatre <i>name</i> (see /cinemas) to wait for your theatres "
            "instead, with a price limit or show-time alerts if you like."
        )
    lines = [f"<b>Your theatres in {city_text(city)}</b>"]
    for i, f in enumerate(favourites, 1):
        lines.append(f"{i}. {html.escape(f.theatre.name or f.theatre.code)}: {html.escape(f.describe())}")
        lines += budget_lines(f, titles or {})
    lines += [
        "",
        "Tap ₹ Price to set a theatre's default budget or one per movie, ⏱ Timing to change "
        "when I alert you, ✕ to remove the theatre. If a movie opens elsewhere in "
        f"{city_text(city)} first, I send one short heads-up.",
    ]
    return "\n".join(lines)


def rule_buttons(token: str, index: int, prefix: str = "") -> list[InlineKeyboardButton]:
    """[₹ Price] [⏱ Timing] [🎬 Format] [✕ Remove] for one favourite."""
    return [
        InlineKeyboardButton(f"{prefix}₹ Price", callback_data=encode_rule(token, index, RULE_PRICE_MENU)),
        InlineKeyboardButton(f"{prefix}⏱ Timing", callback_data=encode_rule(token, index, RULE_TIMING_MENU)),
        InlineKeyboardButton(f"{prefix}🎬 Format", callback_data=encode_rule(token, index, RULE_FORMAT_MENU)),
        InlineKeyboardButton(f"{prefix}✕ Remove", callback_data=encode_rule(token, index, RULE_REMOVE)),
    ]


def theatres_keyboard(token: str, count: int) -> InlineKeyboardMarkup:
    """One numbered row of rule buttons per favourite, matching the /theatres list."""
    return InlineKeyboardMarkup([rule_buttons(token, i, f"{i + 1}. ") for i in range(count)])


def _menu_keyboard(
    choices: Sequence[tuple[str, int | None]], ticked: int | None, data: Callable[[int], str],
    rows: Sequence[int], back: InlineKeyboardButton | None = None,
) -> InlineKeyboardMarkup:
    """Choice buttons laid out `rows` per line (e.g. (1, 3, 3)), choice `ticked` marked ✓,
    then the back button when there is one. `data(i)` is the callback data for choice i."""
    buttons = [
        InlineKeyboardButton(("✓ " if i == ticked else "") + label, callback_data=data(i))
        for i, (label, _) in enumerate(choices)
    ]
    keyboard: list[list[InlineKeyboardButton]] = []
    start = 0
    for size in rows:
        keyboard.append(buttons[start : start + size])
        start += size
    if back is not None:
        keyboard.append([back])
    return InlineKeyboardMarkup(keyboard)


def _index_of(choices: Sequence[tuple[str, int | None]], value: int | None) -> int | None:
    return next((i for i, (_, v) in enumerate(choices) if v == value), None)


def _menu_head(fav: FavouriteTheatre) -> str:
    return (
        f"<b>{html.escape(fav.theatre.name or fav.theatre.code)}</b>\n"
        f"Now: {html.escape(fav.describe())}"
    )


def movie_price_label(fav: FavouriteTheatre, movie_id: str) -> str:
    """'up to ₹200', or 'up to ₹100 (default)' when the movie uses the theatre default."""
    label = price_text(fav.price_for(movie_id))
    return label if fav.has_movie_budget(movie_id) else f"{label} (default)"


def movie_list_menu(
    token: str, index: int, fav: FavouriteTheatre, movies: Sequence[tuple[int, str, str]]
) -> tuple[str, InlineKeyboardMarkup]:
    """₹ Price, step 1: the theatre default or one of the user's movies.
    `movies`: (index into the pending movie list, movie id, title)."""
    text = (
        f"Budget at <b>{_fav_name(fav)}</b> — which movie?\n"
        "<b>All my movies</b> is the theatre default, for movies without their own budget."
    )
    keyboard = [[InlineKeyboardButton(
        f"All my movies · {price_text(fav.max_price)}",
        callback_data=encode_rule(token, index, RULE_DEFAULT_MENU),
    )]]
    keyboard += [
        [InlineKeyboardButton(
            f"{_truncate(title, 40)} · {movie_price_label(fav, movie_id)}",
            callback_data=encode_rule(token, index, RULE_MOVIE_MENU, movie=m),
        )]
        for m, movie_id, title in movies
    ]
    keyboard.append([InlineKeyboardButton("← Back", callback_data=encode_rule(token, index, RULE_BACK))])
    return text, InlineKeyboardMarkup(keyboard)


def price_menu(
    token: str, index: int, fav: FavouriteTheatre, has_movies: bool = False
) -> tuple[str, InlineKeyboardMarkup]:
    """The theatre default budget. Back goes to the movie list when there is one, else to
    /theatres with a note on how per-movie budgets work."""
    text = (
        f"{_menu_head(fav)}\n\nMaximum ticket price (theatre default, for movies without "
        f"their own budget):\n\n<i>{html.escape(PRICE_NOTE)}</i>"
    )
    if has_movies:
        back = InlineKeyboardButton(
            "← Back to the movie list", callback_data=encode_rule(token, index, RULE_PRICE_MENU)
        )
    else:
        text += f"\n\n{html.escape(NO_WATCHES_NOTE)}"
        back = InlineKeyboardButton("← Back", callback_data=encode_rule(token, index, RULE_BACK))
    markup = _menu_keyboard(
        PRICE_CHOICES, _index_of(PRICE_CHOICES, fav.max_price),
        lambda i: encode_rule(token, index, RULE_SET_PRICE, i), (1, 3, 3), back,
    )
    return text, markup


def movie_price_menu(
    token: str, index: int, fav: FavouriteTheatre, movie: int, movie_id: str, title: str
) -> tuple[str, InlineKeyboardMarkup]:
    """₹ Price, step 2 for one movie: its own budget at this theatre, or the default."""
    own = fav.has_movie_budget(movie_id)
    now = price_text(fav.price_for(movie_id)) + ("" if own else " (theatre default)")
    text = (
        f"<b>{html.escape(title)} at {_fav_name(fav)}</b>\nNow: {html.escape(now)}\n\n"
        f"Maximum ticket price for this movie:\n\n<i>{html.escape(PRICE_NOTE)}</i>"
    )
    choices = (
        (f"{MOVIE_PRICE_CHOICES[0][0]} ({price_text(fav.max_price)})", None),
        *MOVIE_PRICE_CHOICES[1:],
    )
    ticked: int | None = MOVIE_DEFAULT_CHOICE
    if own:
        ticked = _index_of(MOVIE_PRICE_CHOICES[1:], fav.price_for(movie_id))
        ticked = None if ticked is None else ticked + 1
    back = InlineKeyboardButton(
        "← Back to the movie list", callback_data=encode_rule(token, index, RULE_PRICE_MENU)
    )
    markup = _menu_keyboard(
        choices, ticked, lambda i: encode_rule(token, index, RULE_SET_MOVIE_PRICE, i, movie),
        (1, 1, 3, 3), back,
    )
    return text, markup


def _defaults_label(favourites: Sequence[FavouriteTheatre]) -> str:
    """Label for the "keep the theatre default" choice. Names the price only when every
    favourite agrees on one, since the choice covers them all."""
    prices = {f.max_price for f in favourites}
    if len(prices) == 1:
        return f"Same as theatre default ({price_text(prices.pop())})"
    return "Use each theatre's default"


def watch_price_menu(
    token: str, title: str, city: City, favourites: Sequence[FavouriteTheatre]
) -> tuple[str, InlineKeyboardMarkup]:
    """The budget question asked right after a /watch pick, before the first check.

    One tap sets this movie's budget at every favourite theatre in the city; /theatres can
    still give one theatre its own budget afterwards. `title` is plain text.
    """
    names = _join([_fav_name(f) for f in favourites])
    text = (
        f"What's your budget for <b>{html.escape(title)}</b>?\n"
        f"It applies at {names} in {city_text(city)}. You can give one theatre a different "
        "budget later in /theatres.\n\n"
        f"<i>{html.escape(PRICE_NOTE)}</i>"
    )
    choices = ((_defaults_label(favourites), None), *MOVIE_PRICE_CHOICES[1:])
    markup = _menu_keyboard(
        choices, None, lambda i: encode_callback(CB_WATCH_PRICE, token, i), (1, 1, 3, 3)
    )
    return text, markup


def theatre_picker(
    token: str, favourites: Sequence[FavouriteTheatre], movie: int, movie_id: str, title: str
) -> tuple[str, InlineKeyboardMarkup]:
    """From a /watch pick: which theatre to give this movie a budget at."""
    text = (
        f"Budget for <b>{html.escape(title)}</b> — which theatre?\n"
        "Theatres where it has no budget of its own use their default."
    )
    keyboard = [
        [InlineKeyboardButton(
            f"{_truncate(theatre_label(f.theatre), 40)} · {movie_price_label(f, movie_id)}",
            callback_data=encode_rule(token, i, RULE_MOVIE_MENU, movie=movie),
        )]
        for i, f in enumerate(favourites)
    ]
    return text, InlineKeyboardMarkup(keyboard)


def format_menu(token: str, index: int, fav: FavouriteTheatre) -> tuple[str, InlineKeyboardMarkup]:
    """Which screen formats to alert for at one theatre.

    Unlike price and timing this is multi-select, so a tap toggles one format and redraws this
    menu instead of going back to /theatres.
    """
    chosen = set(fav.formats)
    text = (
        f"{_menu_head(fav)}\n\nWhich screen formats at this theatre?\n"
        "Tap to turn one on or off; <b>Any format</b> clears them all.\n\n"
        f"<i>{html.escape(FORMAT_NOTE)}</i>"
    )
    buttons = [
        InlineKeyboardButton(
            ("✓ " if (label in chosen if i else not chosen) else "") + label,
            callback_data=encode_rule(token, index, RULE_SET_FORMAT, i),
        )
        for i, label in enumerate(FORMAT_CHOICES)
    ]
    keyboard = [buttons[:1], buttons[1:4], buttons[4:]]
    keyboard.append(
        [InlineKeyboardButton("← Back", callback_data=encode_rule(token, index, RULE_BACK))]
    )
    return text, InlineKeyboardMarkup([row for row in keyboard if row])


def timing_menu(token: str, index: int, fav: FavouriteTheatre) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"{_menu_head(fav)}\n\nWhen should I alert you?\n"
        "• <b>When bookings open</b>: one alert once the movie has a show here within your price.\n"
        "• <b>N min before</b>: an alert for each show with tickets within your price, from that "
        "long before it starts, until you remove the watch."
    )
    markup = _menu_keyboard(
        TIMING_CHOICES, _index_of(TIMING_CHOICES, fav.before_show_minutes),
        lambda i: encode_rule(token, index, RULE_SET_TIMING, i), (1, 2, 2, 2),
        InlineKeyboardButton("← Back", callback_data=encode_rule(token, index, RULE_BACK)),
    )
    return text, markup


def theatre_added_text(fav: FavouriteTheatre, city: City) -> str:
    return (
        f"Added <b>{html.escape(fav.theatre.name)}</b>. "
        f"Your alerts in {city_text(city)} now wait for your theatres.\n"
        f"Rule: {html.escape(fav.describe())}. Change it below or later in /theatres."
    )


def theatre_cap_text(limit: int) -> str:
    return f"You can have up to {limit} theatres; remove one with /theatres."


def cinemas_messages(
    city: City, theatres: Sequence[Theatre], favourite_codes: Collection[str],
    limit: int = MESSAGE_SPLIT_LIMIT,
) -> list[str]:
    """/cinemas: every theatre in the city, numbered, ★ on favourites."""
    lines = [f"<b>Theatres in {city_text(city)}</b> ({len(theatres)})"]
    if not theatres:
        lines.append("None listed right now.")
    else:
        if any(t.code in favourite_codes for t in theatres):
            lines.append("★ = one of your theatres")
        lines.append("")
        lines += [
            f"{i}. {html.escape(t.name or t.code)}" + (" ★" if t.code in favourite_codes else "")
            for i, t in enumerate(theatres, 1)
        ]
    lines += ["", "/addtheatre <i>name</i> to add one."]
    return split_messages(lines, limit)


def movie_list_line(movie: Movie, watched: bool) -> str:
    lang = f" ({html.escape(movie.language)})" if movie.language else ""
    return f"• {html.escape(movie.title)}{lang}" + (" 👁" if watched else "")


def movies_messages(
    city: City, movies: CityMovies, watched_ids: Collection[str], limit: int = MESSAGE_SPLIT_LIMIT
) -> list[str]:
    """/movies: now showing and coming soon, 👁 on movies the user is watching."""
    lines: list[str] = []
    for heading, group in (
        (f"Now showing in {city_text(city)}", movies.now_showing),
        ("Coming soon", movies.upcoming),
    ):
        lines.append(f"<b>{heading}</b> ({len(group)})")
        lines += [movie_list_line(m, m.id in watched_ids) for m in group] or ["None listed."]
        lines.append("")
    if any(m.id in watched_ids for m in (*movies.now_showing, *movies.upcoming)):
        lines.append("👁 = you're watching it")
    lines.append("/watch <i>name</i> to get alerts.")
    return split_messages(lines, limit)


def help_text(
    overrides: Mapping[str, CommandOverride] | None = None, for_admin: bool = False
) -> str:
    """How the bot works, then the command menu as this viewer sees it: current names and
    descriptions, hidden commands left out, and for the admin the admin commands too."""
    items = access.menu(overrides or {}, for_admin=for_admin)
    user_items = [(n, d) for n, d in items if not access.is_admin_command(n)]
    admin_items = [(n, d) for n, d in items if access.is_admin_command(n)]
    lines = [
        "I'll message you when ticket bookings open for a movie in your city.",
        "",
        "1. /city <i>name</i> to set your city",
        "2. /watch <i>movie</i> to pick a movie (/movies lists them)",
        "3. Wait. I check every few minutes and message you once bookings open.",
        "",
        "<b>Favourite theatres</b> (optional)",
        "/addtheatre <i>name</i> makes all your alerts in that city wait for your theatres "
        "(/cinemas lists them). If a movie opens elsewhere in the city first, you get one short "
        "heads-up, then the real alert when one of your theatres opens.",
        "In /theatres, each theatre can have:",
        "• a <b>budget</b>: a default for all your movies there, and optionally one per movie. "
        "/watch asks what you'd pay for the movie you just picked and applies it at all your "
        "theatres; ₹ Price, then the movie, changes it or gives one theatre its own. "
        f"{html.escape(PRICE_NOTE)} Removing a watch removes its budgets.",
        "• a <b>timing</b>: alert once when bookings open, or for each show from 15 min to 2 h "
        "before it starts while tickets within your price are left. Per-show alerts keep coming "
        "until you /remove the watch.",
        "• a <b>format</b>: only alert for IMAX, ATMOS, 4DX, LASER or GOLD screens there. "
        "A show BookMyShow doesn't label still reaches you, so a missing label can't hide a "
        "booking.",
        "",
        "<b>Quiet hours</b> (optional)",
        "/quiet 22:00 08:00 holds alerts about bookings opening until the morning, so a "
        "midnight opening doesn't wake you. Show-time alerts are never held, and /check always "
        "answers right away.",
        "",
        "<b>Commands</b>",
        *(f"/{name} - {html.escape(desc)}" for name, desc in user_items),
    ]
    if admin_items:
        lines += [
            "",
            "<b>Admin</b> (only you see these)",
            *(f"/{name} - {html.escape(desc)}" for name, desc in admin_items),
        ]
    return "\n".join(lines)


def _alerts_in(summary: CycleSummary) -> int:
    """Whether (roughly how many) messages a poll pass sent or watches it finished."""
    return summary.notified + summary.city_alerts + summary.theatre_alerts + summary.show_alerts


# --- access control ---------------------------------------------------------------------------


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _recent(value: str | None, window: timedelta, now: datetime | None = None) -> bool:
    """Whether the ISO timestamp `value` is less than `window` ago."""
    moment = _parse_iso(value)
    now = now or datetime.now(timezone.utc)
    return moment is not None and now - moment < window


def user_display(user: UserRecord) -> str:
    """Plain text (caller escapes): 'Asha (@asha)', 'Asha', '@asha' or the chat id."""
    name = _truncate(user.name or "", 40)
    handle = f"@{user.username}" if user.username else ""
    if name and handle:
        return f"{name} ({handle})"
    return name or handle or str(user.chat_id)


def _touch(state: BotState, update: Update) -> UserRecord | None:
    """Record that the chat was seen. Never raises: a database hiccup mustn't block the bot."""
    chat = update.effective_chat
    if chat is None or state.store is None:
        return None
    try:
        return state.store.touch_user(chat.id, chat.first_name or chat.title, chat.username)
    except Exception:
        log.exception("Could not record chat %s", chat.id)
        return None


def _addressed_elsewhere(first_word: str, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """'/watch@other_bot' in a group is for another bot; CommandHandler ignored those too."""
    _, sep, target = first_word.partition("@")
    if not sep:
        return False
    try:
        username = context.bot.username
    except Exception:  # bot not initialised yet, or no bot at all
        return False
    return isinstance(username, str) and bool(username) and target.lower() != username.lower()


async def _ask_admin(context: ContextTypes.DEFAULT_TYPE, state: BotState, user: UserRecord) -> None:
    """Send the admin an access request with [✓ Allow] [✕ Block], and note when it was sent."""
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✓ Allow", callback_data=encode_callback(CB_ACCESS_REQUEST, "a", user.chat_id)),
        InlineKeyboardButton("✕ Block", callback_data=encode_callback(CB_ACCESS_REQUEST, "b", user.chat_id)),
    ]])
    try:
        await context.bot.send_message(
            chat_id=state.config.admin_chat_id,
            text=f"{html.escape(user_display(user))} wants to use the bot.",
            reply_markup=markup,
        )
    except Exception:
        log.warning("Could not send the admin the access request from chat %s", user.chat_id, exc_info=True)
    try:
        state.store.mark_access_requested(user.chat_id)
    except Exception:
        log.exception("Could not record the access request from chat %s", user.chat_id)


async def _deny(
    update: Update, context: ContextTypes.DEFAULT_TYPE, state: BotState, user: UserRecord | None
) -> None:
    chat = update.effective_chat
    if update.callback_query is not None:
        await update.callback_query.answer()
        return
    msg = update.effective_message
    if chat is None or msg is None:
        return
    if (
        state.mode == access.ACCESS_PRIVATE
        and state.config.admin_chat_id is not None
        and chat.id not in state.blocked
        and user is not None
    ):
        if _recent(user.requested_at, ACCESS_REQUEST_INTERVAL):
            return  # asked the admin less than a day ago; stay quiet
        log.warning("Chat %s asked to use the private bot; asking the admin", chat.id)
        await msg.reply_text(ASKED_ADMIN_TEXT)
        await _ask_admin(context, state, user)
        return
    if chat.id in state.denied_told:
        return
    state.denied_told.add(chat.id)
    log.warning("Denied chat %s (%s)", chat.id, "blocked" if chat.id in state.blocked else "private bot")
    await msg.reply_text(DENIED_TEXT)


async def gate(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every handler (group -1): records the chat, applies access.can_use, then
    checks commands and buttons against the admin's restrictions. Uses only cached state."""
    if not isinstance(update, Update):
        return
    state = _state(context)
    chat = update.effective_chat
    chat_id = chat.id if chat else None
    user = _touch(state, update)
    if not chat_allowed(state, chat_id):
        await _deny(update, context, state, user)
        raise ApplicationHandlerStop
    admin = is_admin(state, chat_id)

    query = update.callback_query
    if query is not None:
        if not access.callback_allowed(query.data, state.overrides, is_admin=admin):
            await query.answer(ADMIN_ONLY_BUTTON_TEXT)
            raise ApplicationHandlerStop
        return

    if not COMMAND_FILTER.check_update(update):
        return
    msg = update.effective_message
    first = msg.text.split()[0]
    if _addressed_elsewhere(first, context):
        return
    canonical = access.resolve_command(first, state.overrides)
    if canonical is None:
        await msg.reply_text(UNKNOWN_COMMAND_TEXT)
        raise ApplicationHandlerStop
    if not access.command_allowed(canonical, state.overrides, is_admin=admin):
        await msg.reply_text(ADMIN_ONLY_TEXT)
        raise ApplicationHandlerStop
    if context.chat_data is not None:
        context.chat_data[COMMAND_KEY] = (update.update_id, canonical)


# --- commands ---------------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    who = (user.username or user.first_name) if user else (chat.username or chat.title or "")
    log.info("chat %s (%s) started the bot", chat.id, who)
    await cmd_help(update, context)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    text = help_text(state.overrides, for_admin=is_admin(state, update.effective_chat.id))
    for part in split_messages(text.split("\n")):
        await update.effective_message.reply_text(part)


def _query_arg(context: ContextTypes.DEFAULT_TYPE) -> str:
    return " ".join(context.args or []).strip()[:MAX_QUERY_LEN]


async def _edit(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit the message, ignoring Telegram's error for an unchanged message (double taps)."""
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def cmd_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    chat_id = update.effective_chat.id
    msg = update.effective_message
    provider = provider_for_chat(state, chat_id)
    query = _query_arg(context)

    if not query:
        current = _store(context).get_user_city(chat_id, provider.name)
        if current:
            await msg.reply_text(
                f"Your city is <b>{html.escape(current.name)}</b>. Change it with /city <i>name</i>."
            )
        else:
            await msg.reply_text("No city set yet. Use /city <i>name</i>, e.g. /city Mumbai.")
        return

    try:
        cities = await provider.find_city(query)
    except ProviderError as exc:
        log.warning("find_city(%r) failed: %s", query, exc)
        await msg.reply_text(provider_down_text(provider.display_name, exc))
        return

    if not cities:
        await msg.reply_text(
            f"I couldn't find a city called <b>{html.escape(query)}</b> on "
            f"{html.escape(provider.display_name)}."
        )
        return

    exact = [c for c in cities if c.name.casefold() == query.casefold()]
    if len(cities) == 1 or len(exact) == 1:
        city = cities[0] if len(cities) == 1 else exact[0]
        await msg.reply_text(_set_city(_store(context), chat_id, provider.name, city))
        return

    cities = cities[:MAX_CHOICES]
    token = put_pending(context.chat_data, CB_CITY, cities, provider=provider.name)
    keyboard = [
        [InlineKeyboardButton(city_label(c), callback_data=encode_callback(CB_CITY, token, i))]
        for i, c in enumerate(cities)
    ]
    await msg.reply_text("Which one?", reply_markup=InlineKeyboardMarkup(keyboard))


def _city_set_text(city: City) -> str:
    return f"City set to <b>{html.escape(city.name)}</b>. Now /watch <i>movie name</i>."


def _set_city(store: Store, chat_id: int, provider: str, city: City) -> str:
    """Save the city and return the reply, noting favourites left behind in the old city."""
    old = store.get_user_city(chat_id, provider)
    store.set_user_city(chat_id, provider, city)
    text = _city_set_text(city)
    if old is not None and old.code != city.code:
        favourites = store.list_favourite_theatres(chat_id, provider, old.code)
        if favourites:
            text += "\n" + city_change_note(old, favourites)
    return text


async def on_city_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    picked = decode_pick(query.data, CB_CITY)
    entry = get_pending(context.chat_data, CB_CITY, picked[0]) if picked else None
    if entry is None or picked[1] >= len(entry["items"]):
        await query.answer()
        await query.edit_message_text(EXPIRED_TEXT)
        return
    city: City = entry["items"][picked[1]]
    text = _set_city(_store(context), update.effective_chat.id, entry["provider"], city)
    drop_pending(context.chat_data, picked[0])
    await query.answer()
    await query.edit_message_text(text)


async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    chat_id = update.effective_chat.id
    msg = update.effective_message
    provider = provider_for_chat(state, chat_id)

    city = _store(context).get_user_city(chat_id, provider.name)
    if city is None:
        await msg.reply_text(SET_CITY_FIRST_TEXT)
        return
    query = _query_arg(context)
    if not query:
        await msg.reply_text("Which movie? Use /watch <i>movie name</i>.")
        return

    try:
        movies = await provider.search_movies(query, city)
    except ProviderError as exc:
        log.warning("search_movies(%r, %s) failed: %s", query, city.code, exc)
        await msg.reply_text(provider_down_text(provider.display_name, exc))
        return

    if not movies:
        await msg.reply_text(
            f"No movies matching <b>{html.escape(query)}</b> on {html.escape(provider.display_name)} "
            f"in {html.escape(city.name)}."
        )
        return

    movies = movies[:MAX_CHOICES]
    token = put_pending(context.chat_data, CB_WATCH, movies, provider=provider.name, city=city)
    keyboard = [
        [InlineKeyboardButton(movie_label(m), callback_data=encode_callback(CB_WATCH, token, i))]
        for i, m in enumerate(movies)
    ]
    await msg.reply_text(
        f"Pick the movie ({html.escape(city.name)}):", reply_markup=InlineKeyboardMarkup(keyboard)
    )


def watch_follow_up(
    status: WatchStatus | None, title: str, city: City, provider_name: str,
    favourites: Sequence[FavouriteTheatre], movie_id: str | None = None,
) -> str | None:
    """The reply after a /watch pick's immediate check, or None when the alert just sent
    (or nothing at all) says enough."""
    if status is None or status.state in ("not_open", "waiting_show"):
        return watch_confirmation(title, city, favourites, movie_id)
    if status.state == "error":
        return check_failed_text(provider_name, city, favourites)
    if status.state == "gone" or status.alerts_sent:
        return None
    return status.line  # open, but its alert went out before (e.g. watching it again)


async def on_watch_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    state = _state(context)
    store = _store(context)
    chat_id = update.effective_chat.id
    picked = decode_pick(query.data, CB_WATCH)
    entry = get_pending(context.chat_data, CB_WATCH, picked[0]) if picked else None
    if entry is None or picked[1] >= len(entry["items"]):
        await query.answer()
        await query.edit_message_text(EXPIRED_TEXT)
        return
    movie: Movie = entry["items"][picked[1]]
    city: City = entry["city"]
    drop_pending(context.chat_data, picked[0])
    await query.answer()

    watch, created = store.add_watch(chat_id, entry["provider"], city, movie)
    title = html.escape(movie.title)
    city_name = html.escape(city.name)
    head = (
        f"Watching <b>{title}</b> in {city_name}."
        if created
        else f"You're already watching <b>{title}</b> in {city_name}."
    )
    await query.edit_message_text(head)

    favourites = store.list_favourites(chat_id, entry["provider"], city.code)
    if favourites:
        # Ask the budget before the first check: a movie that is already open would otherwise
        # alert at any price before the user ever got to say what they would pay. The watch is
        # armed either way, so an unanswered question only means the main cycle checks it next.
        token = put_pending(
            context.chat_data, CB_WATCH_PRICE, [(movie.id, movie.title)],
            provider=entry["provider"], city=city, watch_id=watch.id, movie=movie,
        )
        text, markup = watch_price_menu(token, movie.title, city, favourites)
        await query.message.reply_text(text, reply_markup=markup)
        return
    await _watch_first_check(
        context, query.message, entry["provider"], city, movie, watch.id, favourites
    )


async def _watch_first_check(
    context: ContextTypes.DEFAULT_TYPE, message: Any, provider: str, city: City, movie: Movie,
    watch_id: int, favourites: Sequence[FavouriteTheatre],
) -> None:
    """Check a freshly made watch and reply with what will trigger an alert.

    Deferred until the budget question is answered when the user has favourite theatres, so the
    check can never send an alert that ignores the budget they are about to set.
    """
    state = _state(context)
    status: WatchStatus | None = None
    if state.poller is not None:
        # Sends any alert that is already due through notify, so the poller won't repeat it.
        statuses = await state.poller.check_now([watch_id])
        status = statuses[0] if statuses else None
    text = watch_follow_up(
        status, movie.title, city, provider_display(state.providers, provider), favourites, movie.id
    )
    if not text:
        return
    markup = None
    if favourites:
        budget_token = put_pending(
            context.chat_data, CB_MOVIE_BUDGET, [(movie.id, movie.title)],
            provider=provider, city=city,
        )
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "₹ Different budget per theatre",
            callback_data=encode_callback(CB_MOVIE_BUDGET, budget_token),
        )]])
    await message.reply_text(text, reply_markup=markup)


async def on_watch_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A budget tap on the question asked right after a /watch pick: save it at every favourite
    theatre in the city, then run the first check the pick deferred."""
    query = update.callback_query
    chat_id = update.effective_chat.id
    await query.answer()
    decoded = decode_callback(query.data)
    parts = decoded[1] if decoded and decoded[0] == CB_WATCH_PRICE else []
    entry = (
        get_pending(context.chat_data, CB_WATCH_PRICE, parts[0])
        if len(parts) == 2 and parts[1].isdigit()
        else None
    )
    if entry is None or int(parts[1]) >= len(MOVIE_PRICE_CHOICES):
        # The watch is already armed, so the only thing lost is the shortcut to its budget.
        await _edit(query, WATCH_PRICE_EXPIRED_TEXT)
        return
    choice = int(parts[1])
    store = _store(context)
    provider: str = entry["provider"]
    city: City = entry["city"]
    movie: Movie = entry["movie"]
    movie_id, title = movie.id, movie.title
    drop_pending(context.chat_data, parts[0])

    favourites = store.list_favourites(chat_id, provider, city.code)
    name = f"<b>{html.escape(title)}</b>"
    if not favourites:  # every favourite was removed while the question sat there
        await _edit(query, f"You have no theatres in {city_text(city)} any more, so {name} will "
                           "alert as soon as bookings open there.")
    elif choice == MOVIE_DEFAULT_CHOICE:
        for fav in favourites:
            store.clear_movie_budget(chat_id, provider, city.code, fav.theatre.code, movie_id)
        await _edit(query, f"{name}: using each theatre's own default budget.")
    else:
        value = MOVIE_PRICE_CHOICES[choice][1]
        saved = [
            f for f in favourites
            if store.set_movie_budget(chat_id, provider, city.code, f.theatre.code, movie_id, value)
        ]
        where = _join([_fav_name(f) for f in saved]) or "your theatres"
        await _edit(query, f"{name}: {price_text(value)} at {where}.")

    await _watch_first_check(
        context, query.message, provider, city, movie, entry["watch_id"],
        store.list_favourites(chat_id, provider, city.code),
    )


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    store = _store(context)
    chat_id = update.effective_chat.id
    watches = store.list_watches(chat_id)
    if not watches:
        await update.effective_message.reply_text("You're not watching anything. Use /watch <i>movie</i>.")
        return
    lines = ["<b>Watching</b>"]
    lines += [watch_line(w, provider_display(state.providers, w.provider)) for w in watches]
    provider = provider_for_chat(state, chat_id)
    city = store.get_user_city(chat_id, provider.name)
    if city is not None:
        favourites = store.list_favourites(chat_id, provider.name, city.code)
        if favourites:
            titles = dict(_city_movies(store, chat_id, provider.name, city))
            lines += ["", favourites_summary(city, favourites, titles)]
    for text in split_messages(lines):
        await update.effective_message.reply_text(text)


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    watches = _store(context).list_watches(update.effective_chat.id)
    if not watches:
        await update.effective_message.reply_text("You're not watching anything.")
        return
    keyboard = [
        [InlineKeyboardButton(watch_label(w), callback_data=encode_callback(CB_REMOVE, w.id))]
        for w in watches[:50]
    ]
    await update.effective_message.reply_text(
        "Tap a movie to stop watching it:", reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def on_remove_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    store = _store(context)
    chat_id = update.effective_chat.id
    decoded = decode_callback(query.data)
    await query.answer()
    if decoded is None or len(decoded[1]) != 1 or not decoded[1][0].isdigit():
        await query.edit_message_text(EXPIRED_TEXT)
        return
    watch_id = int(decoded[1][0])
    watch = store.get_watch(watch_id)
    if watch is None or watch.chat_id != chat_id or not store.remove_watch(chat_id, watch_id):
        await query.edit_message_text("That watch is already gone. /list shows what's left.")
        return
    await query.edit_message_text(
        f"Stopped watching <b>{html.escape(watch.movie.title)}</b> in {html.escape(watch.city.name)}."
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    msg = update.effective_message
    watches = _store(context).list_watches(update.effective_chat.id)
    if not watches:
        await msg.reply_text("You're not watching anything. Use /watch <i>movie</i>.")
        return
    if state.poller is None:
        await msg.reply_text("I'm still starting up, try again in a minute.")
        return
    await msg.reply_text(f"Checking {len(watches)} movie{'s' if len(watches) != 1 else ''}…")
    # check_now also sends any alert that is due, so the poller doesn't send it again.
    statuses = await state.poller.check_now([w.id for w in watches])
    lines = [s.line for s in statuses if s.line]
    for text in split_messages(lines or ["Nothing to report."]):
        await msg.reply_text(text)


# --- city listings ----------------------------------------------------------------------------


async def cmd_cinemas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    store = _store(context)
    chat_id = update.effective_chat.id
    msg = update.effective_message
    provider = provider_for_chat(state, chat_id)
    city = store.get_user_city(chat_id, provider.name)
    if city is None:
        await msg.reply_text(SET_CITY_FIRST_TEXT)
        return
    try:
        theatres = await provider.list_theatres(city)
    except NotImplementedError:
        await msg.reply_text(
            f"Theatre listing isn't available for {html.escape(provider.display_name)} yet."
        )
        return
    except ProviderError as exc:
        log.warning("list_theatres(%s) failed: %s", city.code, exc)
        await msg.reply_text(provider_down_text(provider.display_name, exc))
        return
    codes = {t.code for t in store.list_favourite_theatres(chat_id, provider.name, city.code)}
    for text in cinemas_messages(city, theatres, codes):
        await msg.reply_text(text)


async def cmd_movies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    store = _store(context)
    chat_id = update.effective_chat.id
    msg = update.effective_message
    provider = provider_for_chat(state, chat_id)
    city = store.get_user_city(chat_id, provider.name)
    if city is None:
        await msg.reply_text(SET_CITY_FIRST_TEXT)
        return
    try:
        movies = await provider.list_movies(city)
    except NotImplementedError:
        await msg.reply_text(
            f"Movie listing isn't available for {html.escape(provider.display_name)} yet."
        )
        return
    except ProviderError as exc:
        log.warning("list_movies(%s) failed: %s", city.code, exc)
        await msg.reply_text(provider_down_text(provider.display_name, exc))
        return
    watched = {
        w.movie.id for w in store.list_watches(chat_id)
        if w.provider == provider.name and w.city.code == city.code
    }
    for text in movies_messages(city, movies, watched):
        await msg.reply_text(text)


# --- favourite theatres -----------------------------------------------------------------------


async def cmd_addtheatre(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    chat_id = update.effective_chat.id
    msg = update.effective_message
    provider = provider_for_chat(state, chat_id)

    city = _store(context).get_user_city(chat_id, provider.name)
    if city is None:
        await msg.reply_text(SET_CITY_FIRST_TEXT)
        return
    query = _query_arg(context)
    if not query:
        await msg.reply_text(
            "Which theatre? Use /addtheatre <i>name</i>, e.g. /addtheatre PVR Orion. "
            "/cinemas lists them all."
        )
        return

    try:
        theatres = await provider.search_theatres(query, city)
    except NotImplementedError:
        await msg.reply_text(
            f"Theatre alerts aren't available for {html.escape(provider.display_name)} yet."
        )
        return
    except ProviderError as exc:
        log.warning("search_theatres(%r, %s) failed: %s", query, city.code, exc)
        await msg.reply_text(provider_down_text(provider.display_name, exc))
        return

    if not theatres:
        await msg.reply_text(
            f"No theatres matching <b>{html.escape(query)}</b> on "
            f"{html.escape(provider.display_name)} in {city_text(city)}."
        )
        return

    # Always ask, even for one result: theatre names are long and easy to confuse.
    theatres = theatres[:MAX_CHOICES]
    token = put_pending(context.chat_data, CB_THEATRE, theatres, provider=provider.name, city=city)
    keyboard = [
        [InlineKeyboardButton(theatre_label(t), callback_data=encode_callback(CB_THEATRE, token, i))]
        for i, t in enumerate(theatres)
    ]
    await msg.reply_text(
        f"Pick the theatre ({city_text(city)}):", reply_markup=InlineKeyboardMarkup(keyboard)
    )


def _find_favourite(favourites: Sequence[FavouriteTheatre], code: str) -> FavouriteTheatre | None:
    return next((f for f in favourites if f.theatre.code == code), None)


async def on_theatre_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = update.effective_chat.id
    store = _store(context)
    picked = decode_pick(query.data, CB_THEATRE)
    entry = get_pending(context.chat_data, CB_THEATRE, picked[0]) if picked else None
    if entry is None or picked[1] >= len(entry["items"]):
        await query.answer()
        await query.edit_message_text(EXPIRED_TEXT)
        return
    theatre: Theatre = entry["items"][picked[1]]
    city: City = entry["city"]
    provider: str = entry["provider"]
    drop_pending(context.chat_data, picked[0])
    await query.answer()
    try:
        added = store.add_favourite_theatre(chat_id, provider, city, theatre)
    except ValueError:
        await query.edit_message_text(theatre_cap_text(Store.MAX_FAVOURITE_THEATRES))
        return
    fav = _find_favourite(store.list_favourites(chat_id, provider, city.code), theatre.code)
    if fav is None:  # removed again in the meantime
        await query.edit_message_text(f"<b>{html.escape(theatre.name)}</b> isn't in your theatres.")
        return
    if added:
        text = theatre_added_text(fav, city)
    else:
        text = (
            f"<b>{html.escape(theatre.name)}</b> is already one of your theatres in "
            f"{city_text(city)}: {html.escape(fav.describe())}. /theatres shows them all."
        )
    # The same rule buttons as /theatres, for just this theatre.
    token = _put_rule_pending(
        context, [fav], provider, city, _city_movies(store, chat_id, provider, city)
    )
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([rule_buttons(token, 0)]))


def _city_movies(store: Store, chat_id: int, provider: str, city: City) -> list[tuple[str, str]]:
    """(movie_id, title) of the user's active watches in the city, newest first, one per movie."""
    movies: dict[str, str] = {}
    for w in store.list_watches(chat_id):
        if w.provider == provider and w.city.code == city.code:
            movies.setdefault(w.movie.id, w.movie.title)
    return list(movies.items())


def _put_rule_pending(
    context: ContextTypes.DEFAULT_TYPE, favourites: Sequence[FavouriteTheatre], provider: str,
    city: City, movies: Sequence[tuple[str, str]],
) -> str:
    """A rule-button list: favourites by index, plus up to MAX_CHOICES (movie_id, title) the
    ₹ Price movie list offers. Callback data carries only indices into these."""
    return put_pending(
        context.chat_data, CB_RULE, list(favourites), provider=provider, city=city,
        movies=list(movies[:MAX_CHOICES]),
    )


def _theatres_view(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, provider: str, city: City
) -> tuple[str, InlineKeyboardMarkup | None]:
    """The /theatres message: the list with each rule, plus a row of rule buttons per theatre."""
    store = _store(context)
    favourites = store.list_favourites(chat_id, provider, city.code)
    movies = _city_movies(store, chat_id, provider, city)
    text = theatres_list_text(city, favourites, dict(movies))
    if not favourites:
        return text, None
    token = _put_rule_pending(context, favourites, provider, city, movies)
    return text, theatres_keyboard(token, len(favourites))


def _fresh_theatres_view(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, head: str
) -> tuple[str, InlineKeyboardMarkup | None]:
    """`head` above a freshly drawn /theatres list, for buttons whose list is gone."""
    provider = provider_for_chat(_state(context), chat_id)
    city = _store(context).get_user_city(chat_id, provider.name)
    if city is None:
        return f"{head}\n{SET_CITY_FIRST_TEXT}", None
    text, markup = _theatres_view(context, chat_id, provider.name, city)
    return f"{head}\n\n{text}", markup


async def cmd_theatres(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _state(context)
    chat_id = update.effective_chat.id
    provider = provider_for_chat(state, chat_id)
    city = _store(context).get_user_city(chat_id, provider.name)
    if city is None:
        await update.effective_message.reply_text(SET_CITY_FIRST_TEXT)
        return
    text, markup = _theatres_view(context, chat_id, provider.name, city)
    await update.effective_message.reply_text(text, reply_markup=markup)


_CHOICE_COUNTS = {
    RULE_SET_PRICE: len(PRICE_CHOICES),
    RULE_SET_TIMING: len(TIMING_CHOICES),
    RULE_SET_MOVIE_PRICE: len(MOVIE_PRICE_CHOICES),
    RULE_SET_FORMAT: len(FORMAT_CHOICES),
}


def _pick_fits(pick: RulePick, entry: Mapping[str, Any]) -> bool:
    """Every index in the callback points into the pending entry (or the choice list)."""
    if pick.index >= len(entry["items"]):
        return False
    if pick.movie is not None and pick.movie >= len(entry.get("movies", ())):
        return False
    return pick.choice is None or pick.choice < _CHOICE_COUNTS.get(pick.action, 0)


async def on_rule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on a favourite's ₹ Price / ⏱ Timing / 🎬 Format / ✕ Remove button, or on a
    menu choice."""
    query = update.callback_query
    chat_id = update.effective_chat.id
    await query.answer()
    pick = decode_rule(query.data)
    entry = get_pending(context.chat_data, CB_RULE, pick.token) if pick else None
    if entry is None or not _pick_fits(pick, entry):
        await _edit(query, *_fresh_theatres_view(context, chat_id, THEATRES_EXPIRED_TEXT))
        return
    store = _store(context)
    provider: str = entry["provider"]
    city: City = entry["city"]
    code = entry["items"][pick.index].theatre.code
    movies: list[tuple[str, str]] = entry.get("movies", [])

    async def redraw(head: str) -> None:
        drop_pending(context.chat_data, pick.token)
        text, markup = _theatres_view(context, chat_id, provider, city)
        await _edit(query, f"{head}\n\n{text}", markup)

    fav = _find_favourite(store.list_favourites(chat_id, provider, city.code), code)
    if fav is None:
        name = html.escape(entry["items"][pick.index].theatre.name or code)
        await redraw(f"<b>{name}</b> is no longer one of your theatres.")
        return
    name = html.escape(fav.theatre.name or code)

    # The pending movies still watched, as (index into movies, movie_id, title).
    watched = {mid for mid, _ in _city_movies(store, chat_id, provider, city)}
    listed = [(m, mid, title) for m, (mid, title) in enumerate(movies) if mid in watched]
    movie_id = title = ""
    if pick.movie is not None:
        movie_id, title = movies[pick.movie]
        if movie_id not in watched:
            await redraw(f"You're no longer watching <b>{html.escape(title)}</b>.")
            return

    if pick.action == RULE_PRICE_MENU:
        if listed:
            await _edit(query, *movie_list_menu(pick.token, pick.index, fav, listed))
        else:
            await _edit(query, *price_menu(pick.token, pick.index, fav, has_movies=False))
    elif pick.action == RULE_DEFAULT_MENU:
        await _edit(query, *price_menu(pick.token, pick.index, fav, has_movies=bool(listed)))
    elif pick.action == RULE_MOVIE_MENU:
        await _edit(query, *movie_price_menu(pick.token, pick.index, fav, pick.movie, movie_id, title))
    elif pick.action == RULE_TIMING_MENU:
        await _edit(query, *timing_menu(pick.token, pick.index, fav))
    elif pick.action == RULE_FORMAT_MENU:
        await _edit(query, *format_menu(pick.token, pick.index, fav))
    elif pick.action == RULE_SET_FORMAT:
        if pick.choice == FORMAT_ANY_CHOICE:
            formats: tuple[str, ...] = ()
        else:
            # Symmetric difference toggles the tapped format, on or off.
            chosen = set(fav.formats) ^ {SCREEN_FORMATS[pick.choice - 1]}
            formats = tuple(f for f in SCREEN_FORMATS if f in chosen)
        if not store.set_favourite_formats(chat_id, provider, city.code, code, formats):
            await redraw(f"<b>{name}</b> is no longer one of your theatres.")
            return
        # Multi-select: stay in the menu, redrawn from the saved state, so several formats
        # can be turned on without reopening it.
        updated = _find_favourite(store.list_favourites(chat_id, provider, city.code), code)
        if updated is None:
            await redraw(f"<b>{name}</b> is no longer one of your theatres.")
            return
        await _edit(query, *format_menu(pick.token, pick.index, updated))
    elif pick.action == RULE_BACK:
        drop_pending(context.chat_data, pick.token)
        await _edit(query, *_theatres_view(context, chat_id, provider, city))
    elif pick.action == RULE_REMOVE:
        removed = store.remove_favourite_theatre(chat_id, provider, city.code, code)
        await redraw(f"Removed <b>{name}</b>." if removed else f"<b>{name}</b> was already removed.")
    elif pick.action == RULE_SET_MOVIE_PRICE:
        if pick.choice == MOVIE_DEFAULT_CHOICE:
            # False only means it had no budget of its own; the favourite exists (checked above).
            store.clear_movie_budget(chat_id, provider, city.code, code, movie_id)
            now = f"theatre default ({price_text(fav.max_price)})"
        else:
            value = MOVIE_PRICE_CHOICES[pick.choice][1]
            if not store.set_movie_budget(chat_id, provider, city.code, code, movie_id, value):
                await redraw(f"<b>{name}</b> is no longer one of your theatres.")
                return
            now = price_text(value)
        await redraw(f"Saved: <b>{html.escape(title)}</b> at <b>{name}</b>: {now}.")
    elif pick.action == RULE_SET_PRICE:
        value = PRICE_CHOICES[pick.choice][1]
        if not store.set_favourite_max_price(chat_id, provider, city.code, code, value):
            await redraw(f"<b>{name}</b> is no longer one of your theatres.")
            return
        await redraw(f"Saved: default at <b>{name}</b>: {price_text(value)}.")
    else:  # RULE_SET_TIMING
        value = TIMING_CHOICES[pick.choice][1]
        if not store.set_favourite_before_show(chat_id, provider, city.code, code, value):
            await redraw(f"<b>{name}</b> is no longer one of your theatres.")
            return
        fav = dataclasses.replace(fav, before_show_minutes=value)
        await redraw(f"Saved <b>{name}</b>: {html.escape(fav.describe())}.")


async def on_movie_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"₹ Different budget per theatre" under a /watch reply: pick one of your theatres, then
    that movie's price menu there. Replies with a new message so the confirmation stays."""
    query = update.callback_query
    chat_id = update.effective_chat.id
    await query.answer()
    decoded = decode_callback(query.data)
    parts = decoded[1] if decoded and decoded[0] == CB_MOVIE_BUDGET else []
    entry = get_pending(context.chat_data, CB_MOVIE_BUDGET, parts[0]) if len(parts) == 1 else None
    if entry is None:
        text, markup = _fresh_theatres_view(context, chat_id, THEATRES_EXPIRED_TEXT)
        await query.message.reply_text(text, reply_markup=markup)
        return
    store = _store(context)
    provider: str = entry["provider"]
    city: City = entry["city"]
    movie_id, title = entry["items"][0]
    movies = _city_movies(store, chat_id, provider, city)
    if movie_id not in dict(movies):
        text, markup = _theatres_view(context, chat_id, provider, city)
        await query.message.reply_text(
            f"You're no longer watching <b>{html.escape(title)}</b>.\n\n{text}", reply_markup=markup
        )
        return
    favourites = store.list_favourites(chat_id, provider, city.code)
    if not favourites:
        await query.message.reply_text(theatres_list_text(city, []))
        return
    # This movie first (index 0), then the rest, so ← Back to the movie list shows them all.
    movies = [(movie_id, title), *(m for m in movies if m[0] != movie_id)]
    token = _put_rule_pending(context, favourites, provider, city, movies)
    text, markup = theatre_picker(token, favourites, 0, movie_id, title)
    await query.message.reply_text(text, reply_markup=markup)


async def cmd_quiet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/quiet: show the window, or set it from "/quiet 22:00 08:00" / "/quiet off"."""
    store = _store(context)
    chat_id = update.effective_chat.id
    msg = update.effective_message
    args = [a.strip() for a in (context.args or []) if a.strip()]
    if not args:
        text, markup = quiet_view(store.get_quiet_hours(chat_id))
        await msg.reply_text(text, reply_markup=markup)
        return
    if len(args) == 1 and args[0].lower() in ("off", "none", "0"):
        store.set_quiet_hours(chat_id, None)
        await msg.reply_text(quiet_saved_text(None))
        return
    window = parse_quiet_args(args)
    if window is None:
        await msg.reply_text(QUIET_USAGE_TEXT)
        return
    try:
        store.set_quiet_hours(chat_id, window)
    except ValueError as exc:
        await msg.reply_text(html.escape(str(exc), quote=False))
        return
    await msg.reply_text(quiet_saved_text(window))


async def on_quiet_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A preset tap in /quiet: q:<index into QUIET_PRESETS>."""
    query = update.callback_query
    chat_id = update.effective_chat.id
    await query.answer()
    decoded = decode_callback(query.data)
    parts = decoded[1] if decoded and decoded[0] == CB_QUIET else []
    if len(parts) != 1 or not parts[0].isdigit() or int(parts[0]) >= len(QUIET_PRESETS):
        await _edit(query, STALE_BUTTON_TEXT)
        return
    window = QUIET_PRESETS[int(parts[0])][1]
    store = _store(context)
    try:
        store.set_quiet_hours(chat_id, window)
    except ValueError as exc:  # presets are valid, so this means the row was rejected
        log.warning("Could not save quiet hours %s for chat %s: %s", window, chat_id, exc)
        await _edit(query, *quiet_view(store.get_quiet_hours(chat_id), "That didn't save, sorry."))
        return
    await _edit(query, *quiet_view(window, quiet_saved_text(window)))


async def on_stale_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buttons no handler knows, e.g. from an older version of the bot."""
    query = update.callback_query
    await query.answer()
    await _edit(query, STALE_BUTTON_TEXT)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error while handling %r", update, exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("Something went wrong on my side, sorry.")
        except Exception:
            log.debug("Could not send error reply", exc_info=True)


# --- admin ------------------------------------------------------------------------------------

STATUS_LABELS = {
    access.USER_ALLOWED: "✅ allowed",
    access.USER_BLOCKED: "⛔ blocked",
    access.USER_UNKNOWN: "❔ unknown",
}
MODE_TEXT = {
    access.ACCESS_OPEN: "open: anyone can use the bot, except chats you blocked",
    access.ACCESS_PRIVATE: "private: only you, ALLOWED_CHAT_IDS and chats you allowed",
}
# CB_USERS actions; for USERS_PAGE the number is a page, otherwise an index into the list
USER_ACTIONS = {"a": access.USER_ALLOWED, "b": access.USER_BLOCKED, "r": access.USER_UNKNOWN}
USERS_PAGE = "p"
# CB_COMMANDS actions; the number is an index into access.USER_COMMANDS (unused for reset all)
CMD_HIDE, CMD_ADMIN_ONLY, CMD_RESET, CMD_RESET_ALL = "h", "a", "r", "x"
# CB_SETTINGS
SETTING_DEFAULT = "d"  # as:<setting index>:d, use the .env value again
SETTING_MODE = "mode"  # as:mode:<o|p>
MODE_CODES = {"o": access.ACCESS_OPEN, "p": access.ACCESS_PRIVATE}
SETTING_ICONS = ("🔄", "⏱")  # per access.SETTINGS entry, on its line and its buttons
CHAT_ID_RE = re.compile(r"^-?\d{1,16}$")  # Telegram ids fit in 52 bits


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _minutes_text(minutes: float) -> str:
    return f"{minutes:g} min"


def setting_value(state: BotState, spec: access.SettingSpec) -> tuple[float, bool]:
    """Effective minutes for a setting, and True when they come from /settings (not .env)."""
    default = float(getattr(state.config, spec.key))
    stored = state.store.get_setting(spec.key) if state.store is not None else None
    value = access.effective_minutes(spec, stored, default)
    # With a NaN default, only a usable stored value compares equal (NaN != anything).
    return value, access.effective_minutes(spec, stored, math.nan) == value


def _job_for(spec: access.SettingSpec) -> tuple[str, Callable[..., Any], float]:
    """(job name, job callback, first-run delay after a change) for an interval setting."""
    if spec.key == access.WINDOW_INTERVAL.key:
        return WINDOW_JOB, window_job, CHANGED_WINDOW_DELAY_SECONDS
    return POLL_JOB, poll_job, CHANGED_POLL_DELAY_SECONDS


def apply_setting(
    job_queue: Any, state: BotState, spec: access.SettingSpec, first: float | None = None
) -> float:
    """Reschedule the setting's repeating job at its effective interval (and, for the window
    setting, tell the poller). Returns the minutes now in effect."""
    minutes, _ = setting_value(state, spec)
    name, callback, delay = _job_for(spec)
    if job_queue is not None:
        for job in job_queue.get_jobs_by_name(name):
            job.schedule_removal()
        job_queue.run_repeating(
            callback, interval=minutes * 60, first=delay if first is None else first, name=name
        )
    if spec.key == access.WINDOW_INTERVAL.key and state.poller is not None:
        state.poller.window_interval = minutes * 60
    return minutes


async def refresh_menus(bot: Any, state: BotState) -> None:
    """Telegram's command menus: the user menu for everyone, the admin's own in their chat."""
    def commands(for_admin: bool) -> list[BotCommand]:
        return [BotCommand(n, d) for n, d in access.menu(state.overrides, for_admin=for_admin)]

    try:
        await bot.set_my_commands(commands=commands(False), scope=BotCommandScopeDefault())
        if state.config.admin_chat_id is not None:
            await bot.set_my_commands(
                commands=commands(True), scope=BotCommandScopeChat(state.config.admin_chat_id)
            )
    except Exception:
        log.warning("Could not register the command menu", exc_info=True)


async def _admin_state(update: Update, context: ContextTypes.DEFAULT_TYPE) -> BotState | None:
    """The state if this is the admin's chat; otherwise refuse and return None. gate already
    refuses non-admins, so this only backs it up."""
    state = _state(context)
    if is_admin(state, update.effective_chat.id):
        return state
    if update.callback_query is not None:
        await update.callback_query.answer(ADMIN_ONLY_BUTTON_TEXT)
    else:
        await update.effective_message.reply_text(ADMIN_ONLY_TEXT)
    return None


def _admin_pick(data: str | None, kind: str) -> tuple[str, int, str] | None:
    """'<kind>:<token>:<number>:<action>' -> (token, number, action), or None if malformed."""
    decoded = decode_callback(data)
    if decoded is None or decoded[0] != kind:
        return None
    parts = decoded[1]
    if len(parts) != 3 or not parts[0] or not parts[1].isdigit():
        return None
    return parts[0], int(parts[1]), parts[2]


def _head(head: str) -> list[str]:
    return [head, ""] if head else []


# /admin

def admin_overview(state: BotState) -> str:
    store = _require_store(state)
    others = [u for u in store.list_users() if not is_admin(state, u.chat_id)]
    counts = {status: sum(u.status == status for u in others) for status in access.USER_STATUSES}
    now = datetime.now(timezone.utc)
    waiting = sum(
        u.status == access.USER_UNKNOWN and _recent(u.requested_at, PENDING_REQUEST_WINDOW, now)
        for u in others
    )
    edited = sum(1 for name in state.overrides if access.user_command(name))
    lines = [
        "<b>Admin</b>",
        f"Access: {MODE_TEXT[state.mode]}.",
        f"Users: {len(others)} ({counts[access.USER_ALLOWED]} allowed, "
        f"{counts[access.USER_BLOCKED]} blocked, {counts[access.USER_UNKNOWN]} unknown); "
        f"{_plural(waiting, 'access request', 'access requests')} in the last 7 days.",
    ]
    for icon, spec in zip(SETTING_ICONS, access.SETTINGS):
        value, here = setting_value(state, spec)
        lines.append(f"{icon} {spec.label}: {_minutes_text(value)} ({'set here' if here else 'from .env'})")
    lines += [
        f"Edited commands: {edited}.",
        "",
        "/users - list users, allow or block them",
        "/access - make the bot open or private",
        "/commands - rename, describe, hide or restrict commands",
        "/settings - how often I check",
    ]
    return "\n".join(lines)


def _require_store(state: BotState) -> Store:
    if state.store is None:
        raise RuntimeError("Store not initialised")
    return state.store


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is not None:
        await update.effective_message.reply_text(admin_overview(state))


# /users

def user_line(state: BotState, number: int, user: UserRecord) -> str:
    """Two lines for the admin's /users list, chat id included (only the admin sees this)."""
    name = f"<b>{html.escape(_truncate(user.name or '(no name)', 40))}</b>"
    if user.username:
        name += f" (@{html.escape(user.username)})"
    if is_admin(state, user.chat_id):
        status = "👑 admin"
    else:
        status = STATUS_LABELS.get(user.status, html.escape(user.status))
        if user.chat_id in state.config.allowed_chat_ids and user.status != access.USER_BLOCKED:
            status += " (in ALLOWED_CHAT_IDS)"
    seen = html.escape(format_iso_date(user.last_seen, with_weekday=False, with_year=True))
    return (
        f"{number}. {name} · {status}\n"
        f"    {_plural(user.active_watches, 'watch', 'watches')} · last seen {seen} · "
        f"<code>{user.chat_id}</code>"
    )


def users_view(
    state: BotState, chat_data: MutableMapping[str, Any], page: int = 0, head: str = ""
) -> tuple[str, InlineKeyboardMarkup | None]:
    """One page of /users, with [Allow] [Block] [Reset] per user and ‹ Prev / Next › buttons."""
    users = _require_store(state).list_users()
    pages = max(1, math.ceil(len(users) / USERS_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    token = put_pending(chat_data, CB_USERS, [u.chat_id for u in users], page=page)
    title = f"<b>Users</b> ({len(users)})" + (f" · page {page + 1} of {pages}" if pages > 1 else "")
    lines = [*_head(head), title, f"Access: {MODE_TEXT[state.mode]}.", ""]
    keyboard: list[list[InlineKeyboardButton]] = []
    start = page * USERS_PER_PAGE
    for i, user in enumerate(users[start : start + USERS_PER_PAGE], start):
        lines.append(user_line(state, i + 1, user))
        if is_admin(state, user.chat_id):
            continue

        def button(label: str, action: str, status: str | None = None) -> InlineKeyboardButton:
            tick = "✓ " if status is not None and user.status == status else ""
            return InlineKeyboardButton(tick + label, callback_data=encode_callback(CB_USERS, token, i, action))

        keyboard.append([
            button(f"{i + 1}. Allow", "a", access.USER_ALLOWED),
            button("Block", "b", access.USER_BLOCKED),
            button("Reset", "r"),
        ])
    if not users:
        lines.append("Nobody has used the bot yet.")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹ Prev", callback_data=encode_callback(CB_USERS, token, page - 1, USERS_PAGE)))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ›", callback_data=encode_callback(CB_USERS, token, page + 1, USERS_PAGE)))
    if nav:
        keyboard.append(nav)
    lines += ["", "Reset forgets your choice: the user is then treated by the access mode."]
    return "\n".join(lines), InlineKeyboardMarkup(keyboard) if keyboard else None


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is not None:
        text, markup = users_view(state, context.chat_data)
        await update.effective_message.reply_text(text, reply_markup=markup)


async def on_users_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    state = await _admin_state(update, context)
    if state is None:
        return
    pick = _admin_pick(query.data, CB_USERS)
    entry = get_pending(context.chat_data, CB_USERS, pick[0]) if pick else None
    valid = entry is not None and (
        pick[2] == USERS_PAGE or (pick[2] in USER_ACTIONS and pick[1] < len(entry["items"]))
    )
    await query.answer()
    if not valid:
        await _edit(query, *users_view(state, context.chat_data, 0, LIST_EXPIRED_TEXT))
        return
    token, number, action = pick
    drop_pending(context.chat_data, token)
    if action == USERS_PAGE:
        await _edit(query, *users_view(state, context.chat_data, number))
        return
    chat_id = entry["items"][number]
    if is_admin(state, chat_id):
        head = "That's you; the admin always has access."
    else:
        record = _require_store(state).set_user_status(chat_id, USER_ACTIONS[action])
        reload_access(state)
        head = f"{html.escape(user_display(record))}: {STATUS_LABELS[record.status]}."
    await _edit(query, *users_view(state, context.chat_data, entry["page"], head))


# /allow, /deny

async def _set_status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, status: str, command: str, done: str
) -> None:
    state = await _admin_state(update, context)
    if state is None:
        return
    msg = update.effective_message
    args = context.args or []
    if len(args) != 1 or not CHAT_ID_RE.match(args[0]):
        await msg.reply_text(
            f"Use /{command} <i>chat id</i>, e.g. /{command} 123456789. /users shows each chat id."
        )
        return
    chat_id = int(args[0])
    if is_admin(state, chat_id):
        await msg.reply_text("That's your own chat id; the admin always has access.")
        return
    record = _require_store(state).set_user_status(chat_id, status)
    reload_access(state)
    who = f"<code>{chat_id}</code>"
    if record.name or record.username:
        who = f"{html.escape(user_display(record))} ({who})"
    await msg.reply_text(f"{done} {who}.")


async def cmd_allow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_status_command(update, context, access.USER_ALLOWED, "allow", "Allowed")


async def cmd_deny(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_status_command(update, context, access.USER_BLOCKED, "deny", "Blocked")


async def on_access_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """[✓ Allow] [✕ Block] under an access request: ar:<a|b>:<chat_id>."""
    query = update.callback_query
    state = await _admin_state(update, context)
    if state is None:
        return
    decoded = decode_callback(query.data)
    parts = decoded[1] if decoded else []
    await query.answer()
    if len(parts) != 2 or parts[0] not in ("a", "b") or not CHAT_ID_RE.match(parts[1]):
        await _edit(query, STALE_BUTTON_TEXT)
        return
    chat_id = int(parts[1])
    if is_admin(state, chat_id):
        await _edit(query, "That's you; the admin always has access.")
        return
    allow = parts[0] == "a"
    record = _require_store(state).set_user_status(
        chat_id, access.USER_ALLOWED if allow else access.USER_BLOCKED
    )
    reload_access(state)
    who = html.escape(user_display(record))
    if allow:
        await _edit(query, f"Allowed {who}. /users lists everyone.")
        try:
            await context.bot.send_message(chat_id=chat_id, text=LET_IN_TEXT)
        except Exception:
            log.warning("Could not tell chat %s it was let in", chat_id, exc_info=True)
    else:
        await _edit(query, f"Blocked {who}. You can change that in /users.")


# /access

def access_view(state: BotState, head: str = "") -> tuple[str, InlineKeyboardMarkup]:
    lines = [
        *_head(head),
        f"<b>Access</b>: {MODE_TEXT[state.mode]}.",
        "",
        "In private mode, anyone else who writes to the bot is told it's private, and you get "
        "a message with [✓ Allow] [✕ Block] (at most once a day per chat). /users lists everyone.",
    ]
    def button(code: str, label: str) -> InlineKeyboardButton:
        tick = "✓ " if MODE_CODES[code] == state.mode else ""
        return InlineKeyboardButton(tick + label, callback_data=encode_callback(CB_SETTINGS, SETTING_MODE, code))

    return "\n".join(lines), InlineKeyboardMarkup([[button("o", "Open"), button("p", "Private")]])


def set_access_mode(state: BotState, mode: str) -> str:
    """Store the mode. Going from open to private allows every 'unknown' chat that has used
    the bot, so nobody already using it is locked out by surprise. Returns the reply."""
    store = _require_store(state)
    old = state.mode
    if mode == old:
        return f"The bot is already {mode}."
    store.set_setting(access.ACCESS_MODE_KEY, mode)
    allowed = 0
    if old == access.ACCESS_OPEN and mode == access.ACCESS_PRIVATE:
        for user in store.list_users():
            if user.status == access.USER_UNKNOWN and not is_admin(state, user.chat_id):
                store.set_user_status(user.chat_id, access.USER_ALLOWED)
                allowed += 1
    reload_access(state)
    if mode == access.ACCESS_PRIVATE:
        users = _plural(allowed, "existing user was", "existing users were")
        return f"The bot is now private. {users} allowed; block anyone with /users."
    return "The bot is now open: anyone can use it, except chats you blocked."


async def cmd_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is None:
        return
    msg = update.effective_message
    args = [a.lower() for a in context.args or []]
    if not args:
        text, markup = access_view(state)
        await msg.reply_text(text, reply_markup=markup)
    elif len(args) == 1 and args[0] in (access.ACCESS_OPEN, access.ACCESS_PRIVATE):
        await msg.reply_text(set_access_mode(state, args[0]))
    else:
        await msg.reply_text("Use /access open or /access private (or just /access).")


# /commands, /rename, /describe

def commands_view(
    state: BotState, chat_data: MutableMapping[str, Any], head: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    ov = state.overrides
    token = put_pending(chat_data, CB_COMMANDS, [spec.name for spec in access.USER_COMMANDS])
    lines = [*_head(head), "<b>Commands</b> (what users see in the menu and /help)"]
    keyboard: list[list[InlineKeyboardButton]] = []
    for i, spec in enumerate(access.USER_COMMANDS):
        shown = access.command_name(spec.name, ov)
        hidden = access.is_hidden(spec.name, ov)
        restricted = access.is_admin_only(spec.name, ov)
        name = f"/{shown}" + (f" (/{spec.name})" if shown != spec.name else "")
        flags = (["hidden"] if hidden else []) + (["🔒 admin only"] if restricted else [])
        line = f"{i + 1}. {name} - {html.escape(access.command_description(spec.name, ov))}"
        lines.append(line + (f" · {', '.join(flags)}" if flags else ""))
        labels: list[tuple[str, str]] = []
        if spec.restrictable:
            labels += [
                ("Show" if hidden else "Hide", CMD_HIDE),
                ("Everyone" if restricted else "🔒 Admin only", CMD_ADMIN_ONLY),
            ]
        labels.append(("Reset", CMD_RESET))
        keyboard.append([
            InlineKeyboardButton(
                (f"{i + 1}. " if j == 0 else "") + label,
                callback_data=encode_callback(CB_COMMANDS, token, i, action),
            )
            for j, (label, action) in enumerate(labels)
        ])
    keyboard.append([InlineKeyboardButton("Reset all", callback_data=encode_callback(CB_COMMANDS, token, 0, CMD_RESET_ALL))])
    lines += [
        "",
        "/rename <i>command</i> <i>new name</i> renames one, e.g. /rename watch follow; the old "
        "name keeps working. /describe <i>command</i> <i>text</i> changes its menu text. Use "
        "<i>reset</i> as the name or text to undo.",
        "Hidden commands are left out of menus and /help but still work when typed. "
        "🔒 Admin-only commands and their buttons work only for you.",
    ]
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def _commands_changed(context: ContextTypes.DEFAULT_TYPE, state: BotState) -> None:
    reload_access(state)
    await refresh_menus(context.bot, state)


async def cmd_commands(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is not None:
        text, markup = commands_view(state, context.chat_data)
        await update.effective_message.reply_text(text, reply_markup=markup)


async def on_commands_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    state = await _admin_state(update, context)
    if state is None:
        return
    pick = _admin_pick(query.data, CB_COMMANDS)
    entry = get_pending(context.chat_data, CB_COMMANDS, pick[0]) if pick else None
    await query.answer()
    actions = (CMD_HIDE, CMD_ADMIN_ONLY, CMD_RESET, CMD_RESET_ALL)
    if entry is None or pick[2] not in actions or pick[1] >= len(entry["items"]):
        await _edit(query, *commands_view(state, context.chat_data, LIST_EXPIRED_TEXT))
        return
    token, index, action = pick
    drop_pending(context.chat_data, token)
    store = _require_store(state)
    name = entry["items"][index]
    spec = access.user_command(name)
    if spec is None:
        await _edit(query, *commands_view(state, context.chat_data, LIST_EXPIRED_TEXT))
        return
    ov = state.overrides.get(name) or CommandOverride(name)
    shown = access.command_name(name, state.overrides)
    if action in (CMD_HIDE, CMD_ADMIN_ONLY) and not spec.restrictable:
        head = f"/{shown} can't be hidden or restricted."
    elif action == CMD_HIDE:
        store.set_command_override(dataclasses.replace(ov, hidden=not ov.hidden))
        head = (
            f"/{shown} is back in the menu." if ov.hidden
            else f"/{shown} is hidden from menus and /help. It still works when typed."
        )
    elif action == CMD_ADMIN_ONLY:
        store.set_command_override(dataclasses.replace(ov, admin_only=not ov.admin_only))
        head = f"/{shown} is open to everyone again." if ov.admin_only else f"/{shown} is now only for you."
    elif action == CMD_RESET:
        store.clear_command_overrides(name)
        head = f"/{name} is back to how it was built."
    else:
        count = store.clear_command_overrides(None)
        head = f"Every command is back to how it was built ({_plural(count, 'edit', 'edits')} undone)."
    await _commands_changed(context, state)
    await _edit(query, *commands_view(state, context.chat_data, head))


def _user_command_arg(typed: str, overrides: Mapping[str, CommandOverride]) -> str:
    """The canonical user command for a name typed as its canonical name or current alias.
    Raises ValueError with a message fit to show the admin."""
    canonical = access.resolve_command(typed, overrides)
    if canonical is None:
        raise ValueError(f"I don't know /{typed.lstrip('/')}. /commands lists them.")
    if access.user_command(canonical) is None:
        raise ValueError(f"/{canonical} can't be changed.")
    return canonical


async def cmd_rename(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is None:
        return
    msg = update.effective_message
    args = context.args or []
    if len(args) != 2:
        await msg.reply_text(
            "Use /rename <i>command</i> <i>new name</i>, e.g. /rename watch follow. "
            "/rename follow reset goes back to /watch."
        )
        return
    try:
        canonical = _user_command_arg(args[0], state.overrides)
        alias = None if args[1].lower() == "reset" else access.validate_alias(canonical, args[1], state.overrides)
    except ValueError as exc:
        await msg.reply_text(html.escape(str(exc), quote=False))
        return
    ov = state.overrides.get(canonical) or CommandOverride(canonical)
    try:
        _require_store(state).set_command_override(dataclasses.replace(ov, alias=alias))
    except sqlite3.IntegrityError:
        await msg.reply_text(f"/{alias} is already taken.")
        return
    await _commands_changed(context, state)
    if alias:
        await msg.reply_text(f"Users now see /{alias}; /{canonical} still works too.")
    else:
        await msg.reply_text(f"/{canonical} has its original name again.")


async def cmd_describe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is None:
        return
    msg = update.effective_message
    args = context.args or []
    if len(args) < 2:
        await msg.reply_text(
            "Use /describe <i>command</i> <i>menu text</i>, e.g. /describe watch Get an alert "
            "for a movie. /describe watch reset restores the original text."
        )
        return
    text = " ".join(args[1:])
    try:
        canonical = _user_command_arg(args[0], state.overrides)
        desc = None if text.lower() == "reset" else access.validate_description(text)
    except ValueError as exc:
        await msg.reply_text(html.escape(str(exc), quote=False))
        return
    ov = state.overrides.get(canonical) or CommandOverride(canonical)
    _require_store(state).set_command_override(dataclasses.replace(ov, description=desc))
    await _commands_changed(context, state)
    shown = access.command_name(canonical, state.overrides)
    now = html.escape(access.command_description(canonical, state.overrides))
    if desc:
        await msg.reply_text(f"/{shown} now reads: {now}")
    else:
        await msg.reply_text(f"/{shown} has its original text again: {now}")


# /settings

def settings_view(state: BotState, head: str = "") -> tuple[str, InlineKeyboardMarkup]:
    lines = [*_head(head), "<b>Settings</b>"]
    keyboard: list[list[InlineKeyboardButton]] = []
    for i, (icon, spec) in enumerate(zip(SETTING_ICONS, access.SETTINGS)):
        value, here = setting_value(state, spec)
        default = float(getattr(state.config, spec.key))
        source = f"set here; .env says {_minutes_text(default)}" if here else "from .env"
        lines.append(f"{icon} <b>{spec.label}</b>: {_minutes_text(value)} ({source})")
        buttons = [
            InlineKeyboardButton(
                f"{icon} {'✓ ' if here and choice == value else ''}{choice} min",
                callback_data=encode_callback(CB_SETTINGS, i, j),
            )
            for j, choice in enumerate(spec.choices)
        ]
        keyboard += [buttons[k : k + 3] for k in range(0, len(buttons), 3)]
        keyboard.append([InlineKeyboardButton(
            f"{icon} {'' if here else '✓ '}Use .env value ({_minutes_text(default)})",
            callback_data=encode_callback(CB_SETTINGS, i, SETTING_DEFAULT),
        )])
    lines += [
        "",
        "Changes apply right away, no restart needed. Checking more often makes it more likely "
        "that BookMyShow blocks the bot.",
    ]
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = await _admin_state(update, context)
    if state is not None:
        text, markup = settings_view(state)
        await update.effective_message.reply_text(text, reply_markup=markup)


async def on_settings_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """as:<setting index>:<choice index|d> from /settings, as:mode:<o|p> from /access."""
    query = update.callback_query
    state = await _admin_state(update, context)
    if state is None:
        return
    decoded = decode_callback(query.data)
    parts = decoded[1] if decoded else []
    await query.answer()
    if len(parts) == 2 and parts[0] == SETTING_MODE and parts[1] in MODE_CODES:
        await _edit(query, *access_view(state, set_access_mode(state, MODE_CODES[parts[1]])))
        return
    spec = None
    if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) < len(access.SETTINGS):
        spec = access.SETTINGS[int(parts[0])]
        if parts[1] == SETTING_DEFAULT:
            value = None
        elif parts[1].isdigit() and int(parts[1]) < len(spec.choices):
            value = str(spec.choices[int(parts[1])])
        else:
            spec = None
    if spec is None:
        await _edit(query, *settings_view(state, STALE_BUTTON_TEXT))
        return
    _require_store(state).set_setting(spec.key, value)
    minutes = apply_setting(context.job_queue, state, spec)
    head = f"Saved: {spec.label.lower()} {_minutes_text(minutes)}. Applied now."
    await _edit(query, *settings_view(state, head))


# --- dispatch ---------------------------------------------------------------------------------

COMMAND_HANDLERS: dict[str, Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]] = {
    access.START: cmd_start,
    "help": cmd_help,
    "city": cmd_city,
    "watch": cmd_watch,
    "list": cmd_list,
    "remove": cmd_remove,
    "addtheatre": cmd_addtheatre,
    "theatres": cmd_theatres,
    "cinemas": cmd_cinemas,
    "movies": cmd_movies,
    "check": cmd_check,
    "quiet": cmd_quiet,
    "admin": cmd_admin,
    "users": cmd_users,
    "allow": cmd_allow,
    "deny": cmd_deny,
    "access": cmd_access,
    "commands": cmd_commands,
    "rename": cmd_rename,
    "describe": cmd_describe,
    "settings": cmd_settings,
}


async def dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every command message: run the handler for the canonical name gate resolved, so aliases
    work without registering handlers. context.args is the words after the command, as
    CommandHandler gave it."""
    pending = context.chat_data.pop(COMMAND_KEY, None) if context.chat_data is not None else None
    if not pending or pending[0] != update.update_id:
        return  # gate didn't approve this update (e.g. a command for another bot)
    handler = COMMAND_HANDLERS.get(pending[1])
    if handler is None:
        return
    context.args = update.effective_message.text.split()[1:]
    await handler(update, context)


# --- poller wiring ----------------------------------------------------------------------------


async def poll_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    poller = _state(context).poller
    if poller is None:
        return
    summary = await poller.run_once()
    if not summary.overlapped:
        log.info(
            "Poll cycle: checked=%d opened=%d notified=%d errors=%d skipped=%d",
            summary.checked, summary.opened, summary.notified, summary.errors, summary.skipped,
        )


async def window_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Near-showtime pass for "N min before each show" favourites."""
    poller = _state(context).poller
    if poller is None:
        return
    summary = await poller.run_window_once()
    if summary.overlapped:
        return
    level = logging.INFO if _alerts_in(summary) else logging.DEBUG
    log.log(
        level,
        "Window check: checked=%d show_alerts=%d theatre_alerts=%d notified=%d errors=%d",
        summary.checked, summary.show_alerts, summary.theatre_alerts, summary.notified,
        summary.errors,
    )


def data_dir_for(db_path: str) -> str | None:
    """The folder holding the database, where providers keep small caches. None for an
    in-memory database."""
    if not db_path or db_path == ":memory:" or db_path.startswith("file::memory:"):
        return None
    return os.path.dirname(os.path.abspath(os.path.expanduser(db_path)))


async def post_init(application: Application) -> None:
    state: BotState = application.bot_data["state"]
    state.store = Store(state.config.db_path)
    reload_access(state)
    state.providers = build_providers(data_dir_for(state.config.db_path))
    bot = application.bot

    async def notify(chat_id: int, text: str, url: str | None) -> None:
        body, markup = alert_payload(text, url)
        try:
            await bot.send_message(chat_id, body, reply_markup=markup)
        except Forbidden:
            # The user blocked the bot or left the group. Retrying every cycle won't help,
            # so treat it as delivered and let the watch be marked notified.
            log.warning("Chat %s blocked the bot; dropping its alert", chat_id)

    async def admin_alert(text: str) -> None:
        if state.config.admin_chat_id is None:
            log.warning("Admin alert (ADMIN_CHAT_ID not set): %s", text)
            return
        await bot.send_message(state.config.admin_chat_id, text)

    window_minutes, _ = setting_value(state, access.WINDOW_INTERVAL)
    state.poller = Poller(
        state.store, state.providers, notify, admin_alert,
        window_interval=window_minutes * 60,
        # Blocked chats, and in private mode chats nobody allowed, get no alerts. Their
        # watches are kept.
        can_notify=lambda chat_id: chat_allowed(state, chat_id),
    )
    # build_app scheduled the jobs with the .env values; now the stored settings are readable.
    poll_minutes = apply_setting(application.job_queue, state, access.POLL_INTERVAL, FIRST_POLL_DELAY_SECONDS)
    window_minutes = apply_setting(
        application.job_queue, state, access.WINDOW_INTERVAL, FIRST_WINDOW_DELAY_SECONDS
    )
    await refresh_menus(bot, state)
    log.info(
        "Providers: %s; polling every %g min, show-time checks every %g min; access %s",
        ", ".join(state.providers), poll_minutes, window_minutes, state.mode,
    )


async def post_shutdown(application: Application) -> None:
    state: BotState = application.bot_data["state"]
    for provider in state.providers.values():
        try:
            await provider.aclose()
        except Exception:
            log.exception("Error closing provider %s", provider.name)
    if state.store is not None:
        try:
            state.store.close()
        except Exception:
            log.exception("Error closing store")


def build_app(config: Config) -> Application:
    application = (
        ApplicationBuilder()
        .token(config.telegram_token)
        # The library's 5s defaults are too tight for a home connection; one slow reply
        # from api.telegram.org was enough to abort startup.
        .connect_timeout(20)
        .read_timeout(20)
        .write_timeout(20)
        .pool_timeout(10)
        .get_updates_connect_timeout(20)
        .get_updates_read_timeout(30)
        .defaults(
            Defaults(parse_mode=ParseMode.HTML, link_preview_options=LinkPreviewOptions(is_disabled=True))
        )
        # One popular movie opening sends every watcher a message back to back; without this
        # the burst runs into Telegram's flood limits and alerts come back as errors.
        .rate_limiter(AIORateLimiter())
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    state = BotState(config)
    application.bot_data["state"] = state
    if config.admin_chat_id is None:
        log.warning(NO_ADMIN_WARNING)

    application.add_handler(TypeHandler(Update, gate), group=-1)
    application.add_handler(MessageHandler(COMMAND_FILTER, dispatch))
    application.add_handler(CallbackQueryHandler(on_city_pick, pattern=f"^{CB_CITY}:"))
    application.add_handler(CallbackQueryHandler(on_watch_pick, pattern=f"^{CB_WATCH}:"))
    application.add_handler(CallbackQueryHandler(on_remove_pick, pattern=f"^{CB_REMOVE}:"))
    application.add_handler(CallbackQueryHandler(on_theatre_pick, pattern=f"^{CB_THEATRE}:"))
    application.add_handler(CallbackQueryHandler(on_rule, pattern=f"^{CB_RULE}:"))
    application.add_handler(CallbackQueryHandler(on_movie_budget, pattern=f"^{CB_MOVIE_BUDGET}:"))
    application.add_handler(CallbackQueryHandler(on_watch_price, pattern=f"^{CB_WATCH_PRICE}:"))
    application.add_handler(CallbackQueryHandler(on_quiet_button, pattern=f"^{CB_QUIET}:"))
    application.add_handler(CallbackQueryHandler(on_users_button, pattern=f"^{CB_USERS}:"))
    application.add_handler(CallbackQueryHandler(on_commands_button, pattern=f"^{CB_COMMANDS}:"))
    application.add_handler(CallbackQueryHandler(on_settings_button, pattern=f"^{CB_SETTINGS}:"))
    application.add_handler(CallbackQueryHandler(on_access_request, pattern=f"^{CB_ACCESS_REQUEST}:"))
    application.add_handler(CallbackQueryHandler(on_stale_callback))
    application.add_error_handler(on_error)

    if application.job_queue is None:
        raise SystemExit("python-telegram-bot[job-queue] is required for polling")
    # The .env intervals for now; post_init reschedules with the admin's /settings values.
    apply_setting(application.job_queue, state, access.POLL_INTERVAL, FIRST_POLL_DELAY_SECONDS)
    apply_setting(application.job_queue, state, access.WINDOW_INTERVAL, FIRST_WINDOW_DELAY_SECONDS)
    return application


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
