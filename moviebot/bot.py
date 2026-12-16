"""Telegram front end: commands, inline-keyboard callbacks, and the poller jobs."""

from __future__ import annotations

import dataclasses
import html
import logging
import secrets
import time
from collections.abc import Callable, Collection, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from telegram import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    TypeHandler,
)

from moviebot.config import Config
from moviebot.models import City, CityMovies, FavouriteTheatre, Movie, Theatre, Watch
from moviebot.poller import CycleSummary, Poller, WatchStatus, format_iso_date
from moviebot.providers import build_providers
from moviebot.providers.base import Provider, ProviderError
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

# callback data kinds
CB_CITY = "c"  # c:<token>:<index>
CB_WATCH = "w"  # w:<token>:<index>
CB_REMOVE = "rm"  # rm:<watch_id>
CB_THEATRE = "t"  # t:<token>:<index>, add a favourite theatre
CB_RULE = "r"  # r:<token>:<index>:<action>[:<movie>][:<choice>], a favourite's rule buttons
CB_MOVIE_BUDGET = "mb"  # mb:<token>, "₹ Set budget for this movie" after a /watch pick

# CB_RULE actions
# Movie indices point into the pending entry's "movies" list of (movie_id, title).
RULE_PRICE_MENU = "p"  # which movie? (or straight to the default menu when there are none)
RULE_DEFAULT_MENU = "d"  # the theatre default price menu
RULE_TIMING_MENU = "m"
RULE_SET_PRICE = "sp"  # + index into PRICE_CHOICES, the theatre default
RULE_SET_TIMING = "sm"  # + index into TIMING_CHOICES
RULE_MOVIE_MENU = "mm"  # + movie index
RULE_SET_MOVIE_PRICE = "sv"  # + movie index + index into MOVIE_PRICE_CHOICES
RULE_REMOVE = "x"
RULE_BACK = "b"
_RULE_SET_ACTIONS = (RULE_SET_PRICE, RULE_SET_TIMING)  # + choice
_RULE_PLAIN_ACTIONS = (RULE_PRICE_MENU, RULE_DEFAULT_MENU, RULE_TIMING_MENU, RULE_REMOVE, RULE_BACK)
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

COMMANDS = [
    ("city", "Set your city: /city Bengaluru"),
    ("watch", "Watch a movie: /watch Dune"),
    ("list", "Show what you're watching"),
    ("remove", "Stop watching a movie"),
    ("addtheatre", "Add a favourite theatre: /addtheatre PVR Orion"),
    ("theatres", "Your theatres: budgets and alert timing"),
    ("cinemas", "All theatres in your city"),
    ("movies", "Movies showing and coming soon in your city"),
    ("check", "Check your movies right now"),
    ("help", "How this bot works"),
]

PENDING_KEY = "pending"
EXPIRED_TEXT = "That list expired, search again."
THEATRES_EXPIRED_TEXT = "That list expired. Here is the current one."
STALE_BUTTON_TEXT = "That button is out of date. Use the command again."
NO_WATCHES_NOTE = "Use /watch to add movies; then you can give each its own budget here."
SET_CITY_FIRST_TEXT = "Set your city first with /city <i>name</i>."
DENIED_TEXT = "Sorry, this is a private bot."


# --- runtime state ----------------------------------------------------------------------------


@dataclass
class BotState:
    config: Config
    store: Store | None = None
    providers: dict[str, Provider] = field(default_factory=dict)
    poller: Poller | None = None
    denied_told: set[int] = field(default_factory=set)  # chats already told they're not allowed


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


def is_allowed(config: Config, chat_id: int | None) -> bool:
    """Empty allow-list means everyone. The admin chat is always allowed."""
    if not config.allowed_chat_ids:
        return True
    if chat_id is None:
        return False
    return chat_id in config.allowed_chat_ids or chat_id == config.admin_chat_id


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


def provider_down_text(display_name: str) -> str:
    return f"{html.escape(display_name)} isn't responding right now, try again in a bit."


def city_text(city: City) -> str:
    return html.escape(city.name)


def _fav_name(fav: FavouriteTheatre) -> str:
    return html.escape(theatre_label(fav.theatre))


def _duration(minutes: int) -> str:
    return f"{minutes // 60} h" if minutes >= 120 and minutes % 60 == 0 else f"{minutes} min"


def price_text(price: int | None) -> str:
    """Plain text: 'up to ₹200' or 'any price'."""
    return "any price" if price is None else f"up to ₹{price}"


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
    """[₹ Price] [⏱ Timing] [✕ Remove] for one favourite."""
    return [
        InlineKeyboardButton(f"{prefix}₹ Price", callback_data=encode_rule(token, index, RULE_PRICE_MENU)),
        InlineKeyboardButton(f"{prefix}⏱ Timing", callback_data=encode_rule(token, index, RULE_TIMING_MENU)),
        InlineKeyboardButton(f"{prefix}✕ Remove", callback_data=encode_rule(token, index, RULE_REMOVE)),
    ]


def theatres_keyboard(token: str, count: int) -> InlineKeyboardMarkup:
    """One numbered row of rule buttons per favourite, matching the /theatres list."""
    return InlineKeyboardMarkup([rule_buttons(token, i, f"{i + 1}. ") for i in range(count)])


def _menu_keyboard(
    choices: Sequence[tuple[str, int | None]], ticked: int | None, data: Callable[[int], str],
    rows: Sequence[int], back: InlineKeyboardButton,
) -> InlineKeyboardMarkup:
    """Choice buttons laid out `rows` per line (e.g. (1, 3, 3)), choice `ticked` marked ✓,
    then the back button. `data(i)` is the callback data for choice i."""
    buttons = [
        InlineKeyboardButton(("✓ " if i == ticked else "") + label, callback_data=data(i))
        for i, (label, _) in enumerate(choices)
    ]
    keyboard: list[list[InlineKeyboardButton]] = []
    start = 0
    for size in rows:
        keyboard.append(buttons[start : start + size])
        start += size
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


def help_text() -> str:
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
        "• a <b>budget</b>: a default for all your movies there, and optionally one per movie "
        "(₹ Price, then pick the movie, or ₹ Set budget after /watch). "
        f"{html.escape(PRICE_NOTE)} Removing a watch removes its budgets.",
        "• a <b>timing</b>: alert once when bookings open, or for each show from 15 min to 2 h "
        "before it starts while tickets within your price are left. Per-show alerts keep coming "
        "until you /remove the watch.",
        "",
        "<b>Commands</b>",
        *(f"/{name} - {html.escape(desc)}" for name, desc in COMMANDS),
    ]
    return "\n".join(lines)


def _alerts_in(summary: CycleSummary) -> int:
    """Whether (roughly how many) messages a poll pass sent or watches it finished."""
    return summary.notified + summary.city_alerts + summary.theatre_alerts + summary.show_alerts


# --- access control ---------------------------------------------------------------------------


async def gate(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not isinstance(update, Update):
        return
    state = _state(context)
    chat = update.effective_chat
    if is_allowed(state.config, chat.id if chat else None):
        return
    if update.callback_query:
        await update.callback_query.answer()
    elif chat and update.effective_message and chat.id not in state.denied_told:
        state.denied_told.add(chat.id)
        log.warning("Denied chat %s (not in ALLOWED_CHAT_IDS)", chat.id)
        await update.effective_message.reply_text(DENIED_TEXT)
    raise ApplicationHandlerStop


# --- commands ---------------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    who = (user.username or user.first_name) if user else (chat.username or chat.title or "")
    log.info("chat %s (%s) started the bot", chat.id, who)
    await update.effective_message.reply_text(help_text())


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(help_text())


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
        await msg.reply_text(provider_down_text(provider.display_name))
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
        await msg.reply_text(provider_down_text(provider.display_name))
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
    status: WatchStatus | None = None
    if state.poller is not None:
        # Sends any alert that is already due through notify, so the poller won't repeat it.
        statuses = await state.poller.check_now([watch.id])
        status = statuses[0] if statuses else None
    text = watch_follow_up(
        status, movie.title, city, provider_display(state.providers, entry["provider"]), favourites,
        movie.id,
    )
    if text:
        markup = None
        if favourites:
            budget_token = put_pending(
                context.chat_data, CB_MOVIE_BUDGET, [(movie.id, movie.title)],
                provider=entry["provider"], city=city,
            )
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                "₹ Set budget for this movie",
                callback_data=encode_callback(CB_MOVIE_BUDGET, budget_token),
            )]])
        await query.message.reply_text(text, reply_markup=markup)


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
        await msg.reply_text(provider_down_text(provider.display_name))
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
        await msg.reply_text(provider_down_text(provider.display_name))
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
        await msg.reply_text(provider_down_text(provider.display_name))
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
}


def _pick_fits(pick: RulePick, entry: Mapping[str, Any]) -> bool:
    """Every index in the callback points into the pending entry (or the choice list)."""
    if pick.index >= len(entry["items"]):
        return False
    if pick.movie is not None and pick.movie >= len(entry.get("movies", ())):
        return False
    return pick.choice is None or pick.choice < _CHOICE_COUNTS.get(pick.action, 0)


async def on_rule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on a favourite's ₹ Price / ⏱ Timing / ✕ Remove button, or on a menu choice."""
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
    """"₹ Set budget for this movie" under a /watch reply: pick one of your theatres, then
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


async def post_init(application: Application) -> None:
    state: BotState = application.bot_data["state"]
    state.store = Store(state.config.db_path)
    state.providers = build_providers()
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

    state.poller = Poller(
        state.store, state.providers, notify, admin_alert,
        window_interval=state.config.window_check_minutes * 60,
    )
    try:
        await bot.set_my_commands([BotCommand(n, d) for n, d in COMMANDS])
    except Exception:
        log.warning("Could not register the command menu", exc_info=True)
    log.info(
        "Providers: %s; polling every %.1f min, show-time checks every %.1f min",
        ", ".join(state.providers), state.config.poll_interval_minutes,
        state.config.window_check_minutes,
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
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["state"] = BotState(config)

    application.add_handler(TypeHandler(Update, gate), group=-1)
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("city", cmd_city))
    application.add_handler(CommandHandler("watch", cmd_watch))
    application.add_handler(CommandHandler("list", cmd_list))
    application.add_handler(CommandHandler("remove", cmd_remove))
    application.add_handler(CommandHandler("check", cmd_check))
    application.add_handler(CommandHandler("addtheatre", cmd_addtheatre))
    application.add_handler(CommandHandler("theatres", cmd_theatres))
    application.add_handler(CommandHandler("cinemas", cmd_cinemas))
    application.add_handler(CommandHandler("movies", cmd_movies))
    application.add_handler(CallbackQueryHandler(on_city_pick, pattern=f"^{CB_CITY}:"))
    application.add_handler(CallbackQueryHandler(on_watch_pick, pattern=f"^{CB_WATCH}:"))
    application.add_handler(CallbackQueryHandler(on_remove_pick, pattern=f"^{CB_REMOVE}:"))
    application.add_handler(CallbackQueryHandler(on_theatre_pick, pattern=f"^{CB_THEATRE}:"))
    application.add_handler(CallbackQueryHandler(on_rule, pattern=f"^{CB_RULE}:"))
    application.add_handler(CallbackQueryHandler(on_movie_budget, pattern=f"^{CB_MOVIE_BUDGET}:"))
    application.add_handler(CallbackQueryHandler(on_stale_callback))
    application.add_error_handler(on_error)

    if application.job_queue is None:
        raise SystemExit("python-telegram-bot[job-queue] is required for polling")
    application.job_queue.run_repeating(
        poll_job,
        interval=config.poll_interval_minutes * 60,
        first=FIRST_POLL_DELAY_SECONDS,
        name="booking-poller",
    )
    application.job_queue.run_repeating(
        window_job,
        interval=config.window_check_minutes * 60,
        first=FIRST_WINDOW_DELAY_SECONDS,
        name="show-time-poller",
    )
    return application


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
