from __future__ import annotations

import dataclasses
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram import BotCommandScopeChat, BotCommandScopeDefault, CallbackQuery, Chat, Message, MessageEntity, Update, User
from telegram.ext import ApplicationHandlerStop

from moviebot import access
from moviebot import bot as botmod
from moviebot.bot import (
    CALLBACK_DATA_LIMIT,
    CB_CITY,
    CB_MOVIE_BUDGET,
    CB_REMOVE,
    CB_RULE,
    CB_QUIET,
    CB_THEATRE,
    CB_WATCH,
    CB_WATCH_PRICE,
    DENIED_TEXT,
    MAX_BUDGET_LINES,
    MAX_CHOICES,
    FORMAT_CHOICES,
    MAX_PENDING_PER_CHAT,
    MOVIE_PRICE_CHOICES,
    PENDING_TTL_SECONDS,
    PRICE_CHOICES,
    PRICE_NOTE,
    RULE_BACK,
    RULE_DEFAULT_MENU,
    RULE_FORMAT_MENU,
    RULE_MOVIE_MENU,
    RULE_PRICE_MENU,
    RULE_REMOVE,
    RULE_SET_FORMAT,
    RULE_SET_MOVIE_PRICE,
    RULE_SET_PRICE,
    RULE_SET_TIMING,
    RULE_TIMING_MENU,
    TIMING_CHOICES,
    BotState,
    RulePick,
    alert_payload,
    budget_lines,
    check_failed_text,
    cinemas_messages,
    city_change_note,
    decode_callback,
    decode_pick,
    decode_rule,
    encode_callback,
    encode_rule,
    favourites_summary,
    format_menu,
    get_pending,
    help_text,
    movie_label,
    movie_list_menu,
    movie_price_menu,
    movies_messages,
    new_token,
    parse_quiet_args,
    price_menu,
    put_pending,
    quiet_time_label,
    quiet_view,
    quiet_window_label,
    split_messages,
    theatre_added_text,
    theatre_cap_text,
    theatre_label,
    theatre_picker,
    theatres_keyboard,
    theatres_list_text,
    timing_menu,
    watch_confirmation,
    watch_follow_up,
    watch_line,
)
from moviebot.config import Config
from moviebot.models import (
    SCREEN_FORMATS,
    City, CityMovies, CommandOverride, FavouriteTheatre, Movie, Theatre, UserRecord, Watch,
)
from moviebot.poller import CycleSummary, Poller, WatchStatus
from moviebot.providers.base import Provider, ProviderError
from moviebot.storage import Store

CITY = City(code="BANG", name="Bengaluru", slug="bengaluru")
CHAT_ID = 987654321
ORION = Theatre(code="PVOO", name="PVR: Orion Mall, Dr Rajkumar Road")
FORUM = Theatre(code="INFM", name="INOX: Forum Mall <Koramangala> & More")
MIRAJ = Theatre(code="MRSR", name="Miraj Cinemas: SRK Mall")
BROADWAY = Theatre(code="BRDW", name="Broadway Cinemas")
MOVIE = Movie(id="ET1", title="Dune & <Co>", url="https://in.bookmyshow.com/x?a=1&b=2")


# --- callback data ----------------------------------------------------------------------------


def test_callback_round_trip_under_limit():
    token = new_token()
    assert ":" not in token
    data = encode_callback(CB_WATCH, token, 7)
    assert len(data.encode()) <= CALLBACK_DATA_LIMIT
    assert decode_pick(data, CB_WATCH) == (token, 7)
    assert decode_pick(data, CB_CITY) is None
    assert decode_callback(encode_callback(CB_REMOVE, 123456789)) == (CB_REMOVE, ["123456789"])


def test_encode_rejects_oversized():
    with pytest.raises(ValueError):
        encode_callback(CB_WATCH, "x" * 70, 1)


def test_decode_pick_malformed():
    for bad in (None, "", "w", "w:tok", "w:tok:x", "w:tok:1:2", "c:tok:1"):
        assert decode_pick(bad, CB_WATCH) is None


def test_rule_callbacks_fit_at_favourite_cap_with_every_choice():
    token = new_token()
    last = Store.MAX_FAVOURITE_THEATRES - 1
    datas = [
        encode_rule(token, last, a)
        for a in (RULE_PRICE_MENU, RULE_TIMING_MENU, RULE_FORMAT_MENU, RULE_REMOVE, RULE_BACK)
    ]
    datas += [encode_rule(token, last, RULE_SET_PRICE, i) for i in range(len(PRICE_CHOICES))]
    datas += [encode_rule(token, last, RULE_SET_TIMING, i) for i in range(len(TIMING_CHOICES))]
    datas += [encode_rule(token, last, RULE_SET_FORMAT, i) for i in range(len(FORMAT_CHOICES))]
    for data in datas:
        assert len(data.encode()) <= CALLBACK_DATA_LIMIT
        assert data.startswith(f"{CB_RULE}:{token}:{last}:")
        # no names or codes in callback data
        assert ORION.code not in data and "Orion" not in data
    # and the keyboards that use them build without raising
    theatres_keyboard(token, Store.MAX_FAVOURITE_THEATRES)
    fav = FavouriteTheatre(ORION)
    price_menu(token, last, fav)
    timing_menu(token, last, fav)
    format_menu(token, last, fav)
    format_menu(token, last, dataclasses.replace(fav, formats=SCREEN_FORMATS))


def test_rule_round_trip():
    token = new_token()
    for action in (RULE_PRICE_MENU, RULE_TIMING_MENU, RULE_REMOVE, RULE_BACK):
        assert decode_rule(encode_rule(token, 3, action)) == RulePick(token, 3, action)
    for i in range(len(PRICE_CHOICES)):
        assert decode_rule(encode_rule(token, 9, RULE_SET_PRICE, i)) == RulePick(token, 9, RULE_SET_PRICE, i)
    for i in range(len(TIMING_CHOICES)):
        assert decode_rule(encode_rule(token, 0, RULE_SET_TIMING, i)) == RulePick(token, 0, RULE_SET_TIMING, i)


def test_decode_rule_malformed():
    for bad in (
        None, "", "r", "r:tok", "r:tok:1", "r:tok:x:p", "r:tok:1:zz", "r:tok:1:p:2",
        "r:tok:1:sp", "r:tok:1:sp:x", "r::1:p", "t:tok:1:p", "r:tok:1:sp:1:2",
    ):
        assert decode_rule(bad) is None, bad


def test_callback_kinds_are_distinct():
    kinds = [CB_CITY, CB_WATCH, CB_REMOVE, CB_THEATRE, CB_RULE, CB_MOVIE_BUDGET, CB_WATCH_PRICE]
    assert len(set(kinds)) == len(kinds)
    token = new_token()
    assert decode_pick(encode_rule(token, 0, RULE_REMOVE), CB_THEATRE) is None
    assert decode_rule(encode_callback(CB_THEATRE, token, 0)) is None
    data = encode_callback(CB_THEATRE, token, MAX_CHOICES - 1)
    assert decode_pick(data, CB_THEATRE) == (token, MAX_CHOICES - 1)


# --- pending lists ----------------------------------------------------------------------------


def test_pending_store_and_expiry():
    data: dict = {}
    token = put_pending(data, CB_WATCH, ["a", "b"], now=1000.0, city=CITY)
    entry = get_pending(data, CB_WATCH, token, now=1001.0)
    assert entry and entry["items"] == ["a", "b"] and entry["city"] == CITY
    assert get_pending(data, CB_CITY, token, now=1001.0) is None  # wrong kind
    assert get_pending(data, CB_WATCH, "nope", now=1001.0) is None
    assert get_pending(data, CB_WATCH, token, now=1000.0 + PENDING_TTL_SECONDS + 1) is None


def test_pending_store_is_bounded():
    data: dict = {}
    tokens = [put_pending(data, CB_CITY, [i], now=float(i)) for i in range(MAX_PENDING_PER_CHAT + 3)]
    assert len(data["pending"]) == MAX_PENDING_PER_CHAT
    assert get_pending(data, CB_CITY, tokens[0], now=10.0) is None
    assert get_pending(data, CB_CITY, tokens[-1], now=10.0) is not None


# --- labels and small texts -------------------------------------------------------------------


def test_movie_label():
    m = Movie(id="1", title="Dune", language="English", release_date="2026-12-18")
    assert movie_label(m) == "Dune (English, 18 Dec 2026)"
    assert movie_label(Movie(id="2", title="Dune")) == "Dune"
    assert movie_label(Movie(id="3", title="Kantara", release_date="soon")) == "Kantara (soon)"
    long = movie_label(Movie(id="4", title="A" * 200, language="Hindi"))
    assert long.endswith("… (Hindi)") and len(long) <= 60


def test_watch_line_escapes():
    w = Watch(
        id=1, chat_id=1, provider="bookmyshow", city=City("X", "A&B", "x"),
        movie=Movie(id="1", title="<script>"), created_at="2026-12-01T00:00:00Z",
    )
    line = watch_line(w, "BookMyShow")
    assert "&lt;script&gt;" in line and "A&amp;B" in line and "BookMyShow" in line


def test_alert_payload_button_or_text():
    text, markup = alert_payload("hi", "https://in.bookmyshow.com/x")
    assert text == "hi"
    assert markup.inline_keyboard[0][0].url == "https://in.bookmyshow.com/x"
    assert alert_payload("hi", None) == ("hi", None)
    text, markup = alert_payload("hi", "in.bookmyshow.com/x?a=1&b=2")
    assert markup is None and "a=1&amp;b=2" in text


def test_chat_allowed_uses_cached_state():
    open_state = BotState(Config(telegram_token="t"))
    assert open_state.mode == access.ACCESS_OPEN and botmod.chat_allowed(open_state, 5)
    open_state.blocked = {5}
    assert not botmod.chat_allowed(open_state, 5)
    state = BotState(Config(telegram_token="t", admin_chat_id=1, allowed_chat_ids=frozenset({2})))
    assert state.mode == access.ACCESS_PRIVATE  # ALLOWED_CHAT_IDS set and nothing stored
    assert botmod.chat_allowed(state, 1) and botmod.chat_allowed(state, 2)
    assert not botmod.chat_allowed(state, 3) and not botmod.chat_allowed(state, None)
    state.allowed = {3}
    assert botmod.chat_allowed(state, 3)


def test_theatre_label_truncates():
    long = Theatre(code="X", name="Cinepolis: " + "Very Long Mall Name " * 10)
    label = theatre_label(long)
    assert len(label) <= 60 and label.endswith("…")
    assert theatre_label(Theatre(code="X", name="")) == "X"


# --- rules UI ---------------------------------------------------------------------------------


def test_price_and_timing_choices_map_to_stored_values():
    assert PRICE_CHOICES[0] == ("Any price", None)
    assert [v for _, v in PRICE_CHOICES[1:]] == [100, 200, 300, 400, 500, 600]
    assert [label for label, _ in PRICE_CHOICES[1:]] == ["₹100", "₹200", "₹300", "₹400", "₹500", "₹600"]
    assert TIMING_CHOICES[0] == ("When bookings open", None)
    assert [v for _, v in TIMING_CHOICES[1:]] == [15, 30, 45, 60, 90, 120]
    assert TIMING_CHOICES[-1][0] == "2 h before"
    assert TIMING_CHOICES[3][0] == "45 min before"
    # every stored value is accepted by the storage setters' documented ranges
    assert all(v is None or v >= 1 for _, v in PRICE_CHOICES)
    assert all(v is None or 1 <= v <= 720 for _, v in TIMING_CHOICES)


def _button_texts(markup) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def test_theatres_list_text_shows_rules():
    favs = [
        FavouriteTheatre(MIRAJ, max_price=200, before_show_minutes=45),
        FavouriteTheatre(FORUM),
    ]
    text = theatres_list_text(CITY, favs)
    assert "<b>Your theatres in Bengaluru</b>" in text
    assert "1. Miraj Cinemas: SRK Mall: up to ₹200 · 45 min before each show" in text
    assert "2. INOX: Forum Mall &lt;Koramangala&gt; &amp; More: any price · when bookings open" in text
    empty = theatres_list_text(City("X", "A&B", "x"), [])
    assert "/addtheatre" in empty and "any theatre" in empty and "A&amp;B" in empty


def test_theatres_keyboard_has_a_row_per_favourite():
    markup = theatres_keyboard("tok", 2)
    assert len(markup.inline_keyboard) == 2
    assert [b.text for b in markup.inline_keyboard[1]] == [
        "2. ₹ Price", "2. ⏱ Timing", "2. 🎬 Format", "2. ✕ Remove"]
    assert [b.callback_data for b in markup.inline_keyboard[1]] == [
        "r:tok:1:p", "r:tok:1:m", "r:tok:1:f", "r:tok:1:x"]


def test_price_menu():
    fav = FavouriteTheatre(FORUM, max_price=200)
    text, markup = price_menu("tok", 4, fav)
    assert "INOX: Forum Mall &lt;Koramangala&gt;" in text and "Now: up to ₹200" in text
    assert "₹101–200 range or cheaper" in text and PRICE_NOTE.startswith("BookMyShow only shows price ranges")
    labels = _button_texts(markup)
    assert labels == ["Any price", "₹100", "✓ ₹200", "₹300", "₹400", "₹500", "₹600", "← Back"]
    datas = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert datas[0] == "r:tok:4:sp:0" and datas[2] == "r:tok:4:sp:2" and datas[-1] == "r:tok:4:b"


def test_timing_menu():
    text, markup = timing_menu("tok", 0, FavouriteTheatre(MIRAJ))
    assert "Now: any price · when bookings open" in text
    labels = _button_texts(markup)
    assert labels == [
        "✓ When bookings open", "15 min before", "30 min before", "45 min before",
        "60 min before", "90 min before", "2 h before", "← Back",
    ]
    _, markup = timing_menu("tok", 0, FavouriteTheatre(MIRAJ, before_show_minutes=120))
    assert "✓ 2 h before" in _button_texts(markup)


def test_theatre_texts_escape():
    city = City("X", "A&B", "x")
    added = theatre_added_text(FavouriteTheatre(FORUM), city)
    assert "<b>INOX: Forum Mall &lt;Koramangala&gt; &amp; More</b>" in added
    assert "Your alerts in A&amp;B now wait for your theatres." in added
    assert "any price · when bookings open" in added
    assert theatre_cap_text(10) == "You can have up to 10 theatres; remove one with /theatres."
    note = city_change_note(city, [ORION])
    assert "kept for A&amp;B" in note and "own list" in note


def test_favourites_summary_lists_each_rule():
    favs = [FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ, max_price=200, before_show_minutes=45)]
    text = favourites_summary(City("X", "A&B", "x"), favs)
    assert "A&amp;B" in text and "/theatres" in text
    assert "• Broadway Cinemas: any price · when bookings open" in text
    assert "• Miraj Cinemas: SRK Mall: up to ₹200 · 45 min before each show" in text


# --- watch confirmation -----------------------------------------------------------------------


def test_watch_confirmation_no_favourites():
    assert watch_confirmation("Dune & <Co>", CITY, []) == (
        "I'll message you when bookings open for <b>Dune &amp; &lt;Co&gt;</b> in Bengaluru."
    )


def test_watch_confirmation_mixed_rules():
    favs = [FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ, max_price=200, before_show_minutes=45)]
    text = watch_confirmation("Title", CITY, favs)
    assert text.startswith(
        "I'll message you when bookings open for <b>Title</b> at Broadway Cinemas (any price), "
        "and for each show at Miraj Cinemas: SRK Mall with tickets up to ₹200 from 45 min "
        "before it starts."
    )
    assert "/remove" in text


def test_watch_confirmation_only_on_open():
    favs = [FavouriteTheatre(BROADWAY, max_price=300), FavouriteTheatre(FORUM)]
    text = watch_confirmation("Title", CITY, favs)
    assert text == (
        "I'll message you when bookings open for <b>Title</b> at Broadway Cinemas (up to ₹300) "
        "and INOX: Forum Mall &lt;Koramangala&gt; &amp; More (any price)."
    )


def test_watch_confirmation_only_per_show():
    favs = [
        FavouriteTheatre(MIRAJ, before_show_minutes=120),
        FavouriteTheatre(ORION, max_price=100, before_show_minutes=15),
    ]
    text = watch_confirmation("Title", CITY, favs)
    assert text.startswith(
        "I'll message you for each show of <b>Title</b> at Miraj Cinemas: SRK Mall with tickets "
        "available from 2 h before it starts, and at PVR: Orion Mall, Dr Rajkumar Road with "
        "tickets up to ₹100 from 15 min before it starts."
    )
    assert "until you /remove" in text


def test_watch_follow_up_by_state():
    favs = [FavouriteTheatre(MIRAJ, before_show_minutes=45)]
    confirm = watch_confirmation("T", CITY, favs)
    for state in ("not_open", "waiting_show"):
        status = WatchStatus(1, state, "line")
        assert watch_follow_up(status, "T", CITY, "BookMyShow", favs) == confirm
    assert watch_follow_up(None, "T", CITY, "BookMyShow", favs) == confirm
    err = watch_follow_up(WatchStatus(1, "error", "x"), "T", CITY, "BookMyShow", favs)
    assert err == check_failed_text("BookMyShow", CITY, favs) and "keep trying" in err
    sent = WatchStatus(1, "open_theatres", "🎟 open", alerts_sent=1)
    assert watch_follow_up(sent, "T", CITY, "BookMyShow", favs) is None
    assert watch_follow_up(WatchStatus(1, "gone", ""), "T", CITY, "BookMyShow", favs) is None
    before = WatchStatus(1, "open_city", "🎟 <b>T</b>: open")
    assert watch_follow_up(before, "T", CITY, "BookMyShow", []) == "🎟 <b>T</b>: open"
    assert "in Bengaluru" in check_failed_text("BookMyShow", CITY, [])


# --- city listings ----------------------------------------------------------------------------


def test_split_messages_keeps_lines_whole():
    lines = [f"{i}. " + "x" * 50 for i in range(200)]
    messages = split_messages(lines, limit=500)
    assert len(messages) > 1
    assert all(len(m) <= 500 for m in messages)
    assert [line for m in messages for line in m.split("\n")] == lines
    assert split_messages(["a", "", "b"], limit=3) == ["a", "b"]  # no leading blank line
    assert split_messages([]) == []


def test_cinemas_messages_marks_and_escapes():
    theatres = [ORION, FORUM, Theatre("ZZ", "")]
    [text] = cinemas_messages(City("X", "A&B", "x"), theatres, {FORUM.code})
    assert "<b>Theatres in A&amp;B</b> (3)" in text
    assert "1. PVR: Orion Mall, Dr Rajkumar Road\n" in text
    assert "2. INOX: Forum Mall &lt;Koramangala&gt; &amp; More ★" in text
    assert "3. ZZ" in text
    assert text.endswith("/addtheatre <i>name</i> to add one.")
    [empty] = cinemas_messages(CITY, [], set())
    assert "None listed" in empty and "★" not in empty


def test_cinemas_messages_split():
    theatres = [Theatre(f"C{i}", f"Cinema number {i} at Some Long Mall Name, Area") for i in range(300)]
    messages = cinemas_messages(CITY, theatres, {"C150"})
    assert len(messages) > 1 and all(len(m) <= 3500 for m in messages)
    lines = [line for m in messages for line in m.split("\n")]
    assert "151. Cinema number 150 at Some Long Mall Name, Area ★" in lines
    assert "300. Cinema number 299 at Some Long Mall Name, Area" in lines
    assert messages[-1].endswith("to add one.")


def test_movies_messages_sections_marks_and_escapes():
    movies = CityMovies(
        now_showing=(Movie("ET1", "Dune & <Co>", language="English"), Movie("ET2", "Kantara")),
        upcoming=(Movie("ET3", "Avatar 3", language="Hindi"),),
    )
    [text] = movies_messages(CITY, movies, {"ET1", "ET3"})
    assert "<b>Now showing in Bengaluru</b> (2)" in text and "<b>Coming soon</b> (1)" in text
    assert "• Dune &amp; &lt;Co&gt; (English) 👁" in text
    assert "• Kantara\n" in text
    assert "• Avatar 3 (Hindi) 👁" in text
    assert text.index("Now showing") < text.index("Kantara") < text.index("Coming soon") < text.index("Avatar")
    assert text.endswith("/watch <i>name</i> to get alerts.")
    [empty] = movies_messages(CITY, CityMovies(), set())
    assert empty.count("None listed.") == 2 and "👁" not in empty


def test_movies_messages_split():
    movies = CityMovies(now_showing=tuple(Movie(f"E{i}", f"Movie title {i} " * 4) for i in range(300)))
    messages = movies_messages(CITY, movies, set())
    assert len(messages) > 1 and all(len(m) <= 3500 for m in messages)
    assert messages[-1].endswith("to get alerts.")


# --- help, commands, chat id ------------------------------------------------------------------


def test_commands_and_help():
    commands = access.menu({}, for_admin=False)
    names = [name for name, _ in commands]
    for name in ("addtheatre", "theatres", "cinemas", "movies", "check", "watch", "city"):
        assert name in names
    assert all(len(desc) <= 256 and name.islower() for name, desc in commands)
    # every command has a handler, and no handler is unreachable
    assert set(botmod.COMMAND_HANDLERS) == access.RESERVED_NAMES
    text = help_text()
    for cmd in ("/addtheatre", "/theatres", "/cinemas", "/movies", "/watch", "/city"):
        assert cmd in text
    assert "heads-up" in text and "price" in text and "before" in text
    assert "budget" in text and "per movie" in text and "Removing a watch removes its budgets" in text
    assert "chat id" not in text.lower()


# --- handlers, with fakes ---------------------------------------------------------------------


class FakeBot:
    """Records every Bot API call the handlers make."""

    defaults = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            self.calls.append((name, kwargs))
            return True

        return call

    def texts(self, method: str | None = None) -> list[str]:
        methods = (method,) if method else ("send_message", "edit_message_text")
        return [kw.get("text", "") for name, kw in self.calls if name in methods]

    def last(self, method: str) -> dict:
        return [kw for name, kw in self.calls if name == method][-1]


class FakeStore:
    MAX_FAVOURITE_THEATRES = 10

    def __init__(self, city: City | None = CITY, favourites: list[FavouriteTheatre] | None = None):
        self.city = city
        self.favourites = list(favourites or [])
        self.watches: list[Watch] = []
        self.budget_result: bool | None = None  # force set_movie_budget's return value
        self.quiet: dict[int, tuple[int, int]] = {}  # chat id -> quiet hours
        self.users: dict[int, UserRecord] = {}
        self.settings: dict[str, str] = {}
        self.overrides: dict[str, CommandOverride] = {}

    # --- admin data, like Store's v5 methods ---

    def touch_user(self, chat_id, name, username):
        now = _now_iso()
        user = self.users.get(chat_id)
        if user is None:
            user = UserRecord(chat_id, name, username, access.USER_UNKNOWN, now, now)
        else:
            user = dataclasses.replace(
                user, name=name or user.name, username=username or user.username, last_seen=now
            )
        self.users[chat_id] = user
        return user

    def get_user(self, chat_id):
        return self.users.get(chat_id)

    def list_users(self):
        return sorted(self.users.values(), key=lambda u: (u.last_seen, -u.chat_id), reverse=True)

    def set_user_status(self, chat_id, status):
        if status not in access.USER_STATUSES:
            raise ValueError(status)
        now = _now_iso()
        user = self.users.get(chat_id) or UserRecord(chat_id, None, None, access.USER_UNKNOWN, now, now)
        self.users[chat_id] = dataclasses.replace(user, status=status)
        return self.users[chat_id]

    def user_ids_with_status(self, status):
        return {u.chat_id for u in self.users.values() if u.status == status}

    def mark_access_requested(self, chat_id, when=None):
        if chat_id in self.users:
            self.users[chat_id] = dataclasses.replace(self.users[chat_id], requested_at=when or _now_iso())

    def get_setting(self, key):
        return self.settings.get(key)

    def set_setting(self, key, value):
        if value is None:
            self.settings.pop(key, None)
        else:
            self.settings[key] = value

    def list_command_overrides(self):
        return dict(self.overrides)

    def set_command_override(self, override):
        if override == CommandOverride(override.command):
            self.overrides.pop(override.command, None)
        else:
            self.overrides[override.command] = override

    def clear_command_overrides(self, command=None):
        if command is None:
            count = len(self.overrides)
            self.overrides.clear()
            return count
        return 1 if self.overrides.pop(command, None) else 0

    def get_user_city(self, chat_id, provider):
        return self.city

    def set_user_city(self, chat_id, provider, city):
        self.city = city

    def list_favourites(self, chat_id, provider, city_code):
        return list(self.favourites)

    def list_favourite_theatres(self, chat_id, provider, city_code):
        return [f.theatre for f in self.favourites]

    def _set(self, code, **changes) -> bool:
        for i, fav in enumerate(self.favourites):
            if fav.theatre.code == code:
                self.favourites[i] = dataclasses.replace(fav, **changes)
                return True
        return False

    def set_favourite_max_price(self, chat_id, provider, city_code, theatre_code, max_price):
        return self._set(theatre_code, max_price=max_price)

    def set_favourite_before_show(self, chat_id, provider, city_code, theatre_code, minutes):
        return self._set(theatre_code, before_show_minutes=minutes)

    def set_favourite_formats(self, chat_id, provider, city_code, theatre_code, formats):
        return self._set(theatre_code, formats=tuple(formats))

    def get_quiet_hours(self, chat_id):
        return self.quiet.get(chat_id)

    def set_quiet_hours(self, chat_id, window):
        if window is None:
            self.quiet.pop(chat_id, None)
        else:
            start, end = window
            if not (0 <= start <= 1439 and 0 <= end <= 1439):
                raise ValueError("quiet hours must be minutes from midnight (0-1439)")
            if start == end:
                raise ValueError("quiet hours must not start and end at the same minute")
            self.quiet[chat_id] = window

    def set_movie_budget(self, chat_id, provider, city_code, theatre_code, movie_id, max_price):
        if self.budget_result is not None:
            return self.budget_result
        for i, fav in enumerate(self.favourites):
            if fav.theatre.code == theatre_code:
                others = tuple(mp for mp in fav.movie_prices if mp[0] != movie_id)
                self.favourites[i] = dataclasses.replace(fav, movie_prices=(*others, (movie_id, max_price)))
                return True
        return False

    def clear_movie_budget(self, chat_id, provider, city_code, theatre_code, movie_id):
        for i, fav in enumerate(self.favourites):
            if fav.theatre.code == theatre_code and fav.has_movie_budget(movie_id):
                others = tuple(mp for mp in fav.movie_prices if mp[0] != movie_id)
                self.favourites[i] = dataclasses.replace(fav, movie_prices=others)
                return True
        return False

    def add_favourite_theatre(self, chat_id, provider, city, theatre):
        if any(f.theatre.code == theatre.code for f in self.favourites):
            return False
        self.favourites.append(FavouriteTheatre(theatre))
        return True

    def remove_favourite_theatre(self, chat_id, provider, city_code, theatre_code):
        before = len(self.favourites)
        self.favourites = [f for f in self.favourites if f.theatre.code != theatre_code]
        return len(self.favourites) < before

    def add_watch(self, chat_id, provider, city, movie):
        watch = Watch(len(self.watches) + 1, chat_id, provider, city, movie, "2026-12-16T00:00:00Z")
        self.watches.append(watch)
        return watch, True

    def list_watches(self, chat_id, include_notified=False):
        return list(reversed(self.watches))  # newest first, like Store

    def remove_movie(self, movie_id):
        """Like Store.remove_watch: the watch goes, and with it its budgets."""
        self.watches = [w for w in self.watches if w.movie.id != movie_id]
        self.favourites = [
            dataclasses.replace(f, movie_prices=tuple(mp for mp in f.movie_prices if mp[0] != movie_id))
            for f in self.favourites
        ]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class FakeProvider(Provider):
    name = "bookmyshow"
    display_name = "BookMyShow"

    def __init__(self, theatres=None, movies=None, error: Exception | None = None):
        self.theatres = theatres or []
        self.movies = movies or CityMovies()
        self.error = error

    async def find_city(self, query):
        return [CITY]

    async def search_movies(self, query, city):
        return [MOVIE]

    async def check_booking(self, movie, city, theatres=(), all_dates=False, dates=()):
        raise AssertionError("the bot must go through Poller.check_now")

    async def list_theatres(self, city):
        if self.error:
            raise self.error
        return self.theatres

    async def list_movies(self, city):
        if self.error:
            raise self.error
        return self.movies


class FakePoller:
    def __init__(self, statuses: dict[int, WatchStatus] | None = None):
        self.statuses = statuses or {}
        self.checked: list[list[int]] = []

    async def check_now(self, watch_ids):
        self.checked.append(list(watch_ids))
        return [self.statuses.get(i, WatchStatus(i, "not_open", f"⏳ watch {i}: not open yet")) for i in watch_ids]


class FakeJob:
    def __init__(self, callback, interval, first, name):
        self.callback, self.interval, self.first, self.name = callback, interval, first, name
        self.removed = False

    def schedule_removal(self):
        self.removed = True


class FakeJobQueue:
    def __init__(self):
        self.all: list[FakeJob] = []

    def run_repeating(self, callback, interval, first=None, name=None):
        job = FakeJob(callback, interval, first, name)
        self.all.append(job)
        return job

    def get_jobs_by_name(self, name):
        return [j for j in self.all if j.name == name and not j.removed]


def make_env(store=None, provider=None, poller=None, config=None):
    state = BotState(config or Config(telegram_token="t"))
    state.store = store or FakeStore()
    state.providers = {"bookmyshow": provider or FakeProvider()}
    state.poller = poller
    bot = FakeBot()
    context = SimpleNamespace(
        bot_data={"state": state}, chat_data={}, args=[], bot=bot, job_queue=FakeJobQueue()
    )
    return state, context, bot


def _message(
    bot: FakeBot, chat_id: int = CHAT_ID, text: str = "/x", first_name: str = "Asha",
    username: str | None = "asha",
) -> Message:
    chat = Chat(id=chat_id, type="private", first_name=first_name, username=username)
    user = User(id=chat_id, is_bot=False, first_name=first_name, username=username)
    first = text.split()[0] if text.split() else ""
    entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(first))] if first.startswith("/") else []
    msg = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=chat, from_user=user, text=text,
        entities=entities,
    )
    msg.set_bot(bot)
    return msg


def command_update(bot: FakeBot, chat_id: int = CHAT_ID) -> Update:
    update = Update(update_id=1, message=_message(bot, chat_id))
    update.set_bot(bot)
    return update


def callback_update(bot: FakeBot, data: str, chat_id: int = CHAT_ID) -> Update:
    msg = _message(bot, chat_id)
    query = CallbackQuery(id="q", from_user=msg.from_user, chat_instance="ci", message=msg, data=data)
    query.set_bot(bot)
    update = Update(update_id=2, callback_query=query)
    update.set_bot(bot)
    return update


async def test_start_logs_chat_id_and_never_shows_it(caplog):
    _, context, bot = make_env()
    with caplog.at_level(logging.INFO, logger="moviebot.bot"):
        await botmod.cmd_start(command_update(bot), context)
    [text] = bot.texts()
    assert str(CHAT_ID) not in text and "/watch" in text
    assert f"chat {CHAT_ID} (asha) started the bot" in caplog.text
    await botmod.cmd_help(command_update(bot), context)
    assert str(CHAT_ID) not in bot.texts()[-1]


async def test_denied_chat_reply_has_no_chat_id(caplog):
    config = Config(telegram_token="t", allowed_chat_ids=frozenset({1}))
    _, context, bot = make_env(config=config)
    with caplog.at_level(logging.WARNING, logger="moviebot.bot"):
        for _ in range(2):
            with pytest.raises(botmod.ApplicationHandlerStop):
                await botmod.gate(command_update(bot), context)
    assert bot.texts() == [DENIED_TEXT] == ["Sorry, this is a private bot."]  # told once
    assert str(CHAT_ID) in caplog.text and "WARNING" in caplog.text


async def test_theatres_set_price_and_timing_redraws_list():
    store = FakeStore(favourites=[FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ)])
    _, context, bot = make_env(store=store)
    await botmod.cmd_theatres(command_update(bot), context)
    sent = bot.last("send_message")
    assert "2. Miraj Cinemas: SRK Mall: any price · when bookings open" in sent["text"]
    rows = sent["reply_markup"].inline_keyboard
    assert len(rows) == 2
    price_data = rows[1][0].callback_data

    await botmod.on_rule(callback_update(bot, price_data), context)
    menu = bot.last("edit_message_text")
    assert "₹101–200" in menu["text"]
    set_200 = next(
        b.callback_data for row in menu["reply_markup"].inline_keyboard for b in row if b.text == "₹200"
    )
    await botmod.on_rule(callback_update(bot, set_200), context)
    assert store.favourites[1].max_price == 200 and store.favourites[0].max_price is None
    redraw = bot.last("edit_message_text")
    assert "2. Miraj Cinemas: SRK Mall: up to ₹200 · when bookings open" in redraw["text"]

    timing_data = redraw["reply_markup"].inline_keyboard[1][1].callback_data
    await botmod.on_rule(callback_update(bot, timing_data), context)
    menu = bot.last("edit_message_text")
    set_45 = next(
        b.callback_data for row in menu["reply_markup"].inline_keyboard for b in row if b.text == "45 min before"
    )
    await botmod.on_rule(callback_update(bot, set_45), context)
    assert store.favourites[1] == FavouriteTheatre(MIRAJ, max_price=200, before_show_minutes=45)
    assert "up to ₹200 · 45 min before each show" in bot.last("edit_message_text")["text"]

    # back to "any price" / "when bookings open" stores None
    token = decode_rule(bot.last("edit_message_text")["reply_markup"].inline_keyboard[1][0].callback_data).token
    await botmod.on_rule(callback_update(bot, encode_rule(token, 1, RULE_SET_PRICE, 0)), context)
    token = decode_rule(bot.last("edit_message_text")["reply_markup"].inline_keyboard[1][0].callback_data).token
    await botmod.on_rule(callback_update(bot, encode_rule(token, 1, RULE_SET_TIMING, 0)), context)
    assert store.favourites[1] == FavouriteTheatre(MIRAJ)


async def test_rule_stale_token_and_missing_favourite():
    store = FakeStore(favourites=[FavouriteTheatre(BROADWAY)])
    _, context, bot = make_env(store=store)
    def expired_with_fresh_list() -> bool:
        edit = bot.last("edit_message_text")
        return (
            edit["text"].startswith(botmod.THEATRES_EXPIRED_TEXT)
            and "1. Broadway Cinemas" in edit["text"]
            and len(edit["reply_markup"].inline_keyboard) == 1
        )

    await botmod.on_rule(callback_update(bot, encode_rule("deadbeef", 0, RULE_PRICE_MENU)), context)
    assert expired_with_fresh_list()
    await botmod.on_rule(callback_update(bot, "r:garbage"), context)
    assert expired_with_fresh_list()

    token = put_pending(context.chat_data, CB_RULE, [FavouriteTheatre(BROADWAY)], provider="bookmyshow", city=CITY)
    await botmod.on_rule(callback_update(bot, encode_rule(token, 5, RULE_REMOVE)), context)  # index out of range
    assert expired_with_fresh_list()
    await botmod.on_rule(callback_update(bot, encode_rule(token, 0, RULE_SET_PRICE, 99)), context)  # bad choice
    assert expired_with_fresh_list()
    # a movie index the entry doesn't have
    await botmod.on_rule(callback_update(bot, encode_rule(token, 0, RULE_MOVIE_MENU, movie=0)), context)
    assert expired_with_fresh_list()
    assert store.favourites == [FavouriteTheatre(BROADWAY)]

    store.favourites = []  # removed elsewhere since the list was drawn
    await botmod.on_rule(callback_update(bot, encode_rule(token, 0, RULE_SET_PRICE, 2)), context)
    text = bot.texts("edit_message_text")[-1]
    assert "Broadway Cinemas</b> is no longer one of your theatres" in text and "/addtheatre" in text


async def test_rule_remove_button():
    store = FakeStore(favourites=[FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ)])
    _, context, bot = make_env(store=store)
    token = put_pending(context.chat_data, CB_RULE, store.list_favourites(0, "", ""), provider="bookmyshow", city=CITY)
    await botmod.on_rule(callback_update(bot, encode_rule(token, 0, RULE_REMOVE)), context)
    assert [f.theatre for f in store.favourites] == [MIRAJ]
    edit = bot.last("edit_message_text")
    assert edit["text"].startswith("Removed <b>Broadway Cinemas</b>.")
    assert "1. Miraj Cinemas" in edit["text"] and len(edit["reply_markup"].inline_keyboard) == 1
    assert get_pending(context.chat_data, CB_RULE, token) is None  # old buttons retired


async def test_addtheatre_pick_shows_rule_buttons():
    store = FakeStore(favourites=[])
    _, context, bot = make_env(store=store)
    token = put_pending(context.chat_data, CB_THEATRE, [MIRAJ], provider="bookmyshow", city=CITY)
    await botmod.on_theatre_pick(callback_update(bot, encode_callback(CB_THEATRE, token, 0)), context)
    edit = bot.last("edit_message_text")
    assert "Added <b>Miraj Cinemas: SRK Mall</b>" in edit["text"]
    [row] = edit["reply_markup"].inline_keyboard
    assert [b.text for b in row] == ["₹ Price", "⏱ Timing", "🎬 Format", "✕ Remove"]
    await botmod.on_rule(callback_update(bot, row[0].callback_data), context)
    assert "Maximum ticket price" in bot.last("edit_message_text")["text"]


async def test_cinemas_and_movies_handlers():
    provider = FakeProvider(
        theatres=[BROADWAY, MIRAJ],
        movies=CityMovies(now_showing=(MOVIE,), upcoming=(Movie("ET9", "Later"),)),
    )
    store = FakeStore(favourites=[FavouriteTheatre(MIRAJ)])
    store.add_watch(CHAT_ID, "bookmyshow", CITY, MOVIE)
    _, context, bot = make_env(store=store, provider=provider)
    await botmod.cmd_cinemas(command_update(bot), context)
    assert "2. Miraj Cinemas: SRK Mall ★" in bot.texts()[-1]
    await botmod.cmd_movies(command_update(bot), context)
    assert "• Dune &amp; &lt;Co&gt; 👁" in bot.texts()[-1] and "• Later\n" in bot.texts()[-1]


async def test_listings_need_city_and_handle_provider_errors():
    _, context, bot = make_env(store=FakeStore(city=None))
    await botmod.cmd_cinemas(command_update(bot), context)
    await botmod.cmd_movies(command_update(bot), context)
    assert bot.texts() == [botmod.SET_CITY_FIRST_TEXT] * 2

    _, context, bot = make_env(provider=FakeProvider(error=ProviderError("blocked")))
    await botmod.cmd_cinemas(command_update(bot), context)
    assert "isn't responding" in bot.texts()[-1]
    _, context, bot = make_env(provider=FakeProvider(error=NotImplementedError()))
    await botmod.cmd_movies(command_update(bot), context)
    assert "isn't available" in bot.texts()[-1]


async def test_check_uses_check_now_lines():
    store = FakeStore()
    store.add_watch(CHAT_ID, "bookmyshow", CITY, MOVIE)
    store.add_watch(CHAT_ID, "bookmyshow", CITY, Movie("ET2", "Other"))
    poller = FakePoller({2: WatchStatus(2, "open_theatres", "🎟 <b>Other</b>: open at Miraj", alerts_sent=1)})
    _, context, bot = make_env(store=store, poller=poller)
    await botmod.cmd_check(command_update(bot), context)
    assert poller.checked == [[2, 1]]  # list_watches order: newest first
    assert bot.texts()[-1] == "🎟 <b>Other</b>: open at Miraj\n⏳ watch 1: not open yet"


async def test_watch_pick_asks_the_budget_before_the_first_check():
    """With favourites, the pick arms the watch and asks the budget; the check waits for it, so
    a movie that is already open cannot alert at any price first."""
    store = FakeStore(favourites=[FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ, 200, 45)])
    poller = FakePoller()
    _, context, bot = make_env(store=store, poller=poller)
    token = put_pending(context.chat_data, CB_WATCH, [MOVIE], provider="bookmyshow", city=CITY)
    await botmod.on_watch_pick(callback_update(bot, encode_callback(CB_WATCH, token, 0)), context)
    assert poller.checked == []  # nothing checked until the budget is answered
    assert store.watches[0].movie == MOVIE  # but the watch is already armed
    assert bot.texts("edit_message_text")[-1] == "Watching <b>Dune &amp; &lt;Co&gt;</b> in Bengaluru."
    asked = bot.last("send_message")
    assert "What's your budget for <b>Dune &amp; &lt;Co&gt;</b>?" in asked["text"]
    assert "Broadway Cinemas and Miraj Cinemas: SRK Mall in Bengaluru" in asked["text"]
    assert _button_texts(asked["reply_markup"]) == [
        "Use each theatre's default", "Any price",
        "₹100", "₹200", "₹300", "₹400", "₹500", "₹600",
    ]

    # the tap saves the budget at every favourite, then runs the check the pick deferred
    await botmod.on_watch_price(callback_update(bot, _data_for(asked["reply_markup"], "₹300")), context)
    assert poller.checked == [[1]]
    assert [f.price_for(MOVIE.id) for f in store.favourites] == [300, 300]
    assert bot.texts("edit_message_text")[-1] == (
        "<b>Dune &amp; &lt;Co&gt;</b>: up to ₹300 at Broadway Cinemas and Miraj Cinemas: SRK Mall."
    )
    assert bot.texts("send_message")[-1] == watch_confirmation(
        MOVIE.title, CITY, store.favourites, MOVIE.id
    )


async def test_watch_price_default_choice_and_expiry():
    store = FakeStore(favourites=[FavouriteTheatre(MIRAJ, max_price=100)])
    poller = FakePoller()
    _, context, bot = make_env(store=store, poller=poller)
    token = put_pending(context.chat_data, CB_WATCH, [MOVIE], provider="bookmyshow", city=CITY)
    await botmod.on_watch_pick(callback_update(bot, encode_callback(CB_WATCH, token, 0)), context)
    asked = bot.last("send_message")
    # one favourite, so the default choice can name its price
    assert _button_texts(asked["reply_markup"])[0] == "Same as theatre default (up to ₹100)"
    await botmod.on_watch_price(
        callback_update(bot, _data_for(asked["reply_markup"], "Same as theatre default")), context
    )
    assert store.favourites[0].movie_prices == ()  # no budget of its own
    assert bot.texts("edit_message_text")[-1] == (
        "<b>Dune &amp; &lt;Co&gt;</b>: using each theatre's own default budget."
    )
    assert poller.checked == [[1]]  # the deferred check still runs

    # an expired question leaves the watch armed and says so, and a malformed index is refused
    for data in (f"{CB_WATCH_PRICE}:deadbeef:1", f"{CB_WATCH_PRICE}:deadbeef:x"):
        await botmod.on_watch_price(callback_update(bot, data), context)
        assert bot.texts("edit_message_text")[-1] == botmod.WATCH_PRICE_EXPIRED_TEXT
    assert poller.checked == [[1]]  # and checks nothing again


async def test_watch_pick_after_alert_sends_nothing_extra():
    poller = FakePoller({1: WatchStatus(1, "open_city", "🎟 open", alerts_sent=1)})
    _, context, bot = make_env(poller=poller)
    token = put_pending(context.chat_data, CB_WATCH, [MOVIE], provider="bookmyshow", city=CITY)
    await botmod.on_watch_pick(callback_update(bot, encode_callback(CB_WATCH, token, 0)), context)
    assert bot.texts("send_message") == []


async def test_list_shows_rule_summary():
    store = FakeStore(favourites=[FavouriteTheatre(MIRAJ, 200, 45)])
    store.add_watch(CHAT_ID, "bookmyshow", CITY, MOVIE)
    _, context, bot = make_env(store=store)
    await botmod.cmd_list(command_update(bot), context)
    text = bot.texts()[-1]
    assert "• <b>Dune &amp; &lt;Co&gt;</b> in Bengaluru on BookMyShow" in text
    assert "• Miraj Cinemas: SRK Mall: up to ₹200 · 45 min before each show" in text


async def test_window_job_logs_debug_unless_it_sent(caplog):
    class WindowPoller:
        def __init__(self, summary):
            self.summary = summary

        async def run_window_once(self):
            return self.summary

    cases = (
        (CycleSummary(checked=1), logging.DEBUG),
        (CycleSummary(checked=1, show_alerts=2), logging.INFO),
        (CycleSummary(checked=1, theatre_alerts=1), logging.INFO),
    )
    for summary, level in cases:
        _, context, _ = make_env(poller=WindowPoller(summary))
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="moviebot.bot"):
            await botmod.window_job(context)
        [record] = [r for r in caplog.records if "Window check" in r.getMessage()]
        assert record.levelno == level
    # an overlapped pass logs nothing
    _, context, _ = make_env(poller=WindowPoller(CycleSummary(overlapped=True)))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="moviebot.bot"):
        await botmod.window_job(context)
    assert not [r for r in caplog.records if "Window check" in r.getMessage()]


def test_poller_accepts_window_wiring():
    poller = Poller(FakeStore(), {}, None, None, window_interval=3 * 60)
    assert poller.window_interval == 180


# --- per-movie budgets ------------------------------------------------------------------------

BHAARATH = Movie(id="ET7", title="Mr Bhaarath")


def _datas(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _data_for(markup, prefix: str) -> str:
    """Callback data of the first button whose label starts with `prefix`."""
    return next(b.callback_data for row in markup.inline_keyboard for b in row if b.text.startswith(prefix))


def test_budget_callbacks_fit_at_the_extremes():
    token = new_token()
    last_fav = Store.MAX_FAVOURITE_THEATRES - 1
    last_movie = MAX_CHOICES - 1
    datas = [encode_rule(token, last_fav, a) for a in (RULE_PRICE_MENU, RULE_DEFAULT_MENU, RULE_BACK)]
    datas += [encode_rule(token, last_fav, RULE_SET_PRICE, i) for i in range(len(PRICE_CHOICES))]
    datas += [encode_rule(token, last_fav, RULE_MOVIE_MENU, movie=m) for m in range(MAX_CHOICES)]
    datas += [
        encode_rule(token, last_fav, RULE_SET_MOVIE_PRICE, i, m)
        for m in range(MAX_CHOICES) for i in range(len(MOVIE_PRICE_CHOICES))
    ]
    datas.append(encode_callback(CB_MOVIE_BUDGET, token))
    for data in datas:
        assert len(data.encode()) <= CALLBACK_DATA_LIMIT
        assert "ET" not in data and "Bhaarath" not in data and MIRAJ.code not in data

    # every keyboard builds at 10 favourites x 8 movies with long names
    long_title = "Mr Bhaarath " * 20
    fav = FavouriteTheatre(
        Theatre("C9", "Cinema " * 30), max_price=100,
        movie_prices=tuple((f"ET{m}", 200) for m in range(MAX_CHOICES)),
    )
    movies = [(m, f"ET{m}", long_title) for m in range(MAX_CHOICES)]
    _, markup = movie_list_menu(token, last_fav, fav, movies)
    assert len(markup.inline_keyboard) == MAX_CHOICES + 2
    assert all(len(b.text) <= 64 for row in markup.inline_keyboard for b in row)
    _, markup = movie_price_menu(token, last_fav, fav, last_movie, f"ET{last_movie}", long_title)
    assert len(_datas(markup)) == len(MOVIE_PRICE_CHOICES) + 1
    favs = [dataclasses.replace(fav, theatre=Theatre(f"C{i}", "Cinema " * 30)) for i in range(10)]
    _, markup = theatre_picker(token, favs, last_movie, f"ET{last_movie}", long_title)
    assert _datas(markup)[-1] == f"r:{token}:{last_fav}:mm:{last_movie}"


def test_budget_rule_round_trip():
    token = new_token()
    assert decode_rule(encode_rule(token, 9, RULE_DEFAULT_MENU)) == RulePick(token, 9, RULE_DEFAULT_MENU)
    for m in range(MAX_CHOICES):
        pick = decode_rule(encode_rule(token, 2, RULE_MOVIE_MENU, movie=m))
        assert pick == RulePick(token, 2, RULE_MOVIE_MENU, movie=m)
        for i in range(len(MOVIE_PRICE_CHOICES)):
            pick = decode_rule(encode_rule(token, 2, RULE_SET_MOVIE_PRICE, i, m))
            assert pick == RulePick(token, 2, RULE_SET_MOVIE_PRICE, choice=i, movie=m)
    assert encode_rule("tok", 1, RULE_SET_MOVIE_PRICE, 3, 5) == "r:tok:1:sv:5:3"
    assert encode_rule("tok", 1, RULE_MOVIE_MENU, movie=4) == "r:tok:1:mm:4"
    for bad in (
        "r:tok:1:mm", "r:tok:1:mm:x", "r:tok:1:mm:1:2", "r:tok:1:sv", "r:tok:1:sv:1",
        "r:tok:1:sv:1:x", "r:tok:1:sv:1:2:3", "r:tok:1:d:0", "r:tok:1:sp:1:2",
    ):
        assert decode_rule(bad) is None, bad
    assert decode_callback(encode_callback(CB_MOVIE_BUDGET, token)) == (CB_MOVIE_BUDGET, [token])
    kinds = [CB_CITY, CB_WATCH, CB_REMOVE, CB_THEATRE, CB_RULE, CB_MOVIE_BUDGET]
    assert len(set(kinds)) == len(kinds)
    assert not any(f"{CB_MOVIE_BUDGET}:x".startswith(f"{k}:") for k in kinds if k != CB_MOVIE_BUDGET)


def test_movie_list_menu_labels():
    fav = FavouriteTheatre(MIRAJ, max_price=100, movie_prices=(("ET7", 200), ("ET8", None)))
    movies = [(0, "ET7", "Mr Bhaarath"), (1, "ET8", "Kantara"), (3, "ET1", "Dune & <Co>")]
    text, markup = movie_list_menu("tok", 3, fav, movies)
    assert "Budget at <b>Miraj Cinemas: SRK Mall</b> — which movie?" in text
    assert _button_texts(markup) == [
        "All my movies · up to ₹100",
        "Mr Bhaarath · up to ₹200",
        "Kantara · any price",
        "Dune & <Co> · up to ₹100 (default)",
        "← Back",
    ]
    assert _datas(markup) == ["r:tok:3:d", "r:tok:3:mm:0", "r:tok:3:mm:1", "r:tok:3:mm:3", "r:tok:3:b"]
    _, markup = movie_list_menu("tok", 0, FavouriteTheatre(MIRAJ), movies[:1])
    assert _button_texts(markup)[:2] == ["All my movies · any price", "Mr Bhaarath · any price (default)"]


def test_movie_price_menu_ticks_current_choice():
    fav = FavouriteTheatre(MIRAJ, max_price=100)
    text, markup = movie_price_menu("tok", 1, fav, 2, "ET7", "Mr <B>")
    assert "<b>Mr &lt;B&gt; at Miraj Cinemas: SRK Mall</b>" in text
    assert "Now: up to ₹100 (theatre default)" in text and "₹101–200 range or cheaper" in text
    assert _button_texts(markup) == [
        "✓ Same as theatre default (up to ₹100)", "Any price",
        "₹100", "₹200", "₹300", "₹400", "₹500", "₹600", "← Back to the movie list",
    ]
    datas = _datas(markup)
    assert datas[:3] == ["r:tok:1:sv:2:0", "r:tok:1:sv:2:1", "r:tok:1:sv:2:2"] and datas[-1] == "r:tok:1:p"

    own = dataclasses.replace(fav, movie_prices=(("ET7", 200),))
    text, markup = movie_price_menu("tok", 1, own, 2, "ET7", "T")
    labels = _button_texts(markup)
    assert "Now: up to ₹200\n" in text
    assert labels[0] == "Same as theatre default (up to ₹100)" and "✓ ₹200" in labels
    any_price = dataclasses.replace(fav, movie_prices=(("ET7", None),))
    labels = _button_texts(movie_price_menu("tok", 1, any_price, 2, "ET7", "T")[1])
    assert labels[1] == "✓ Any price" and sum(t.startswith("✓") for t in labels) == 1


def test_default_price_menu_back_and_note():
    fav = FavouriteTheatre(MIRAJ, max_price=100)
    text, markup = price_menu("tok", 0, fav, has_movies=True)
    assert "theatre default" in text and botmod.NO_WATCHES_NOTE not in text and "₹101–200" in text
    assert _button_texts(markup)[-1] == "← Back to the movie list" and _datas(markup)[-1] == "r:tok:0:p"
    assert "✓ ₹100" in _button_texts(markup)
    text, markup = price_menu("tok", 0, fav)
    assert "Use /watch to add movies; then you can give each its own budget here." in text
    assert _button_texts(markup)[-1] == "← Back" and _datas(markup)[-1] == "r:tok:0:b"


def test_theatres_list_text_lists_movie_budgets():
    fav = FavouriteTheatre(MIRAJ, max_price=100, movie_prices=(("ET7", 200), ("ET8", None), ("GONE", 300)))
    titles = {"ET7": "Mr Bhaarath", "ET8": "Kantara <2>"}
    lines = theatres_list_text(CITY, [fav, FavouriteTheatre(FORUM)], titles).split("\n")
    i = lines.index("1. Miraj Cinemas: SRK Mall: up to ₹100 · when bookings open")
    assert lines[i + 1 : i + 3] == ["   · Mr Bhaarath: up to ₹200", "   · Kantara &lt;2&gt;: any price"]
    assert lines[i + 3].startswith("2. INOX")  # the budget without a watch is skipped
    assert not any("₹300" in line for line in lines)
    # without titles, no budget lines
    assert "   · " not in theatres_list_text(CITY, [fav])


def test_budget_lines_cap():
    fav = FavouriteTheatre(MIRAJ, movie_prices=tuple((f"M{i}", 100 * (i % 6 + 1)) for i in range(9)))
    titles = {f"M{i}": f"Movie {i}" for i in range(9)}
    lines = budget_lines(fav, titles)
    assert len(lines) == MAX_BUDGET_LINES == 5
    assert lines[0] == "   · Movie 0: up to ₹100" and lines[-1] == "   · +5 more"
    five = dataclasses.replace(fav, movie_prices=fav.movie_prices[:5])
    lines = budget_lines(five, titles)
    assert len(lines) == 5 and lines[-1] == "   · Movie 4: up to ₹500"
    text = theatres_list_text(CITY, [fav], titles)
    assert text.count("   · ") == 5 and "+5 more" in text


def test_watch_confirmation_uses_the_movies_own_budget():
    favs = [
        FavouriteTheatre(MIRAJ, max_price=100, movie_prices=(("ET7", 200),)),
        FavouriteTheatre(BROADWAY, max_price=100, movie_prices=(("ET7", None),)),
    ]
    text = watch_confirmation("Mr Bhaarath", CITY, favs, "ET7")
    assert text == (
        "I'll message you when bookings open for <b>Mr Bhaarath</b> at Miraj Cinemas: SRK Mall "
        "(up to ₹200) and Broadway Cinemas (any price)."
    )
    other = watch_confirmation("Other", CITY, favs, "ET9")
    assert "Miraj Cinemas: SRK Mall (up to ₹100) and Broadway Cinemas (up to ₹100)" in other
    assert watch_follow_up(None, "Mr Bhaarath", CITY, "BookMyShow", favs, "ET7") == text
    per_show = [FavouriteTheatre(MIRAJ, 100, 45, movie_prices=(("ET7", 300),))]
    assert "with tickets up to ₹300 from 45 min" in watch_confirmation("T", CITY, per_show, "ET7")


def test_favourites_summary_counts_movie_budgets():
    favs = [
        FavouriteTheatre(MIRAJ, 100, movie_prices=(("ET7", 200), ("ET8", None), ("GONE", 300))),
        FavouriteTheatre(BROADWAY, movie_prices=(("ET7", 300),)),
        FavouriteTheatre(FORUM),
    ]
    text = favourites_summary(CITY, favs, {"ET7": "a", "ET8": "b"})
    assert "• Miraj Cinemas: SRK Mall: up to ₹100 · when bookings open (+2 movie budgets)" in text
    assert "• Broadway Cinemas: any price · when bookings open (+1 movie budget)" in text
    assert text.endswith("&amp; More: any price · when bookings open")


async def test_list_summary_counts_movie_budgets():
    store = FakeStore(favourites=[FavouriteTheatre(MIRAJ, 100, movie_prices=(("ET7", 200),))])
    store.add_watch(CHAT_ID, "bookmyshow", CITY, BHAARATH)
    _, context, bot = make_env(store=store)
    await botmod.cmd_list(command_update(bot), context)
    assert "• Miraj Cinemas: SRK Mall: up to ₹100 · when bookings open (+1 movie budget)" in bot.texts()[-1]


def _budget_env(favourites=None):
    store = FakeStore(favourites=favourites or [FavouriteTheatre(MIRAJ, max_price=100)])
    store.add_watch(CHAT_ID, "bookmyshow", CITY, MOVIE)
    store.add_watch(CHAT_ID, "bookmyshow", CITY, BHAARATH)
    _, context, bot = make_env(store=store)

    async def tap(prefix: str, method: str = "edit_message_text") -> dict:
        """Tap the button labelled `prefix` on the last message drawn with `method`."""
        data = _data_for(bot.last(method)["reply_markup"], prefix)
        await botmod.on_rule(callback_update(bot, data), context)
        return bot.last("edit_message_text")

    return store, context, bot, tap


async def test_price_skips_to_default_menu_without_watches():
    store = FakeStore(favourites=[FavouriteTheatre(MIRAJ)])
    store.add_watch(CHAT_ID, "bookmyshow", City("MUMBAI", "Mumbai", "mumbai"), BHAARATH)  # other city
    _, context, bot = make_env(store=store)
    await botmod.cmd_theatres(command_update(bot), context)
    await botmod.on_rule(callback_update(bot, _data_for(bot.last("send_message")["reply_markup"], "1. ₹ Price")), context)
    menu = bot.last("edit_message_text")
    assert "Maximum ticket price" in menu["text"] and "which movie" not in menu["text"]
    assert botmod.NO_WATCHES_NOTE in menu["text"]
    await botmod.on_rule(callback_update(bot, _data_for(menu["reply_markup"], "₹200")), context)
    assert store.favourites[0].max_price == 200
    assert bot.last("edit_message_text")["text"].startswith("Saved: default at <b>Miraj Cinemas: SRK Mall</b>: up to ₹200.")


async def test_default_budget_round_trip():
    store, context, bot, tap = _budget_env()
    await botmod.cmd_theatres(command_update(bot), context)
    menu = await tap("1. ₹ Price", "send_message")
    assert "Budget at <b>Miraj Cinemas: SRK Mall</b> — which movie?" in menu["text"]
    assert _button_texts(menu["reply_markup"]) == [
        "All my movies · up to ₹100",
        "Mr Bhaarath · up to ₹100 (default)",  # newest watch first
        "Dune & <Co> · up to ₹100 (default)",
        "← Back",
    ]
    default = await tap("All my movies")
    assert "₹101–200" in default["text"] and "✓ ₹100" in _button_texts(default["reply_markup"])
    assert "which movie?" in (await tap("← Back to the movie list"))["text"]
    await tap("All my movies")
    redraw = await tap("₹300")
    assert store.favourites[0] == FavouriteTheatre(MIRAJ, max_price=300)
    assert redraw["text"].startswith("Saved: default at <b>Miraj Cinemas: SRK Mall</b>: up to ₹300.")
    assert "1. Miraj Cinemas: SRK Mall: up to ₹300 · when bookings open" in redraw["text"]
    await tap("1. ₹ Price")
    await tap("All my movies")
    redraw = await tap("Any price")
    assert store.favourites[0].max_price is None
    assert redraw["text"].startswith("Saved: default at <b>Miraj Cinemas: SRK Mall</b>: any price.")
    # ← Back from the movie list returns to /theatres
    await tap("1. ₹ Price")
    assert "<b>Your theatres in Bengaluru</b>" in (await tap("← Back"))["text"]


async def test_movie_budget_round_trips():
    store, context, bot, tap = _budget_env()
    await botmod.cmd_theatres(command_update(bot), context)
    await tap("1. ₹ Price", "send_message")
    menu = await tap("Mr Bhaarath")
    assert "<b>Mr Bhaarath at Miraj Cinemas: SRK Mall</b>" in menu["text"]
    assert _button_texts(menu["reply_markup"])[0] == "✓ Same as theatre default (up to ₹100)"

    redraw = await tap("₹200")
    assert store.favourites[0] == FavouriteTheatre(MIRAJ, max_price=100, movie_prices=(("ET7", 200),))
    assert redraw["text"].startswith(
        "Saved: <b>Mr Bhaarath</b> at <b>Miraj Cinemas: SRK Mall</b>: up to ₹200.\n"
    )
    assert "   · Mr Bhaarath: up to ₹200" in redraw["text"]

    labels = _button_texts((await tap("1. ₹ Price"))["reply_markup"])
    assert "Mr Bhaarath · up to ₹200" in labels and "Dune & <Co> · up to ₹100 (default)" in labels
    menu = await tap("Mr Bhaarath")
    assert "✓ ₹200" in _button_texts(menu["reply_markup"])
    redraw = await tap("Any price")
    assert store.favourites[0].movie_prices == (("ET7", None),)
    assert redraw["text"].startswith("Saved: <b>Mr Bhaarath</b> at <b>Miraj Cinemas: SRK Mall</b>: any price.")
    assert "   · Mr Bhaarath: any price" in redraw["text"]

    await tap("1. ₹ Price")
    menu = await tap("Mr Bhaarath")
    assert "✓ Any price" in _button_texts(menu["reply_markup"])
    redraw = await tap("Same as theatre default")
    assert store.favourites[0] == FavouriteTheatre(MIRAJ, max_price=100)
    assert redraw["text"].startswith(
        "Saved: <b>Mr Bhaarath</b> at <b>Miraj Cinemas: SRK Mall</b>: theatre default (up to ₹100)."
    )
    assert "   · " not in redraw["text"]


async def test_movie_budget_stale_removed_watch_favourite_and_failed_save():
    store, context, bot, tap = _budget_env()
    await botmod.on_rule(callback_update(bot, encode_rule("deadbeef", 0, RULE_SET_MOVIE_PRICE, 3, 0)), context)
    expired = bot.last("edit_message_text")
    assert expired["text"].startswith(botmod.THEATRES_EXPIRED_TEXT) and "1. Miraj Cinemas" in expired["text"]
    assert store.favourites[0].movie_prices == ()

    await tap("1. ₹ Price")
    await tap("Mr Bhaarath")
    set_200 = _data_for(bot.last("edit_message_text")["reply_markup"], "₹200")

    # the watch was removed meanwhile, and storage dropped its budgets
    store.remove_movie("ET7")
    await botmod.on_rule(callback_update(bot, set_200), context)
    edit = bot.last("edit_message_text")
    assert edit["text"].startswith("You're no longer watching <b>Mr Bhaarath</b>.")
    assert "1. Miraj Cinemas" in edit["text"] and store.favourites[0].movie_prices == ()
    labels = _button_texts((await tap("1. ₹ Price"))["reply_markup"])
    assert labels == ["All my movies · up to ₹100", "Dune & <Co> · up to ₹100 (default)", "← Back"]

    # set_movie_budget returns False
    store.budget_result = False
    await tap("Dune")
    redraw = await tap("₹200")
    assert "Miraj Cinemas: SRK Mall</b> is no longer one of your theatres" in redraw["text"]
    assert store.favourites[0].movie_prices == ()

    # the favourite was removed meanwhile
    store.budget_result = None
    await tap("1. ₹ Price")
    await tap("Dune")
    set_300 = _data_for(bot.last("edit_message_text")["reply_markup"], "₹300")
    store.favourites = []
    await botmod.on_rule(callback_update(bot, set_300), context)
    text = bot.last("edit_message_text")["text"]
    assert text.startswith("<b>Miraj Cinemas: SRK Mall</b> is no longer one of your theatres.")
    assert "/addtheatre" in text


async def test_watch_pick_offers_movie_budget_at_a_theatre():
    store = FakeStore(favourites=[FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ, max_price=100)])
    store.add_watch(CHAT_ID, "bookmyshow", CITY, BHAARATH)  # an older watch
    _, context, bot = make_env(store=store, poller=FakePoller())
    token = put_pending(context.chat_data, CB_WATCH, [MOVIE], provider="bookmyshow", city=CITY)
    await botmod.on_watch_pick(callback_update(bot, encode_callback(CB_WATCH, token, 0)), context)
    # answer the budget question with "keep each theatre's default", leaving no per-movie budget
    asked = bot.last("send_message")
    await botmod.on_watch_price(
        callback_update(bot, _data_for(asked["reply_markup"], "Use each theatre's default")), context
    )
    sent = bot.last("send_message")
    assert sent["text"] == watch_confirmation(MOVIE.title, CITY, store.favourites, MOVIE.id)
    [[button]] = sent["reply_markup"].inline_keyboard
    assert button.text == "₹ Different budget per theatre"
    assert button.callback_data.startswith(f"{CB_MOVIE_BUDGET}:") and MOVIE.id not in button.callback_data

    await botmod.on_movie_budget(callback_update(bot, button.callback_data), context)
    picker = bot.last("send_message")
    assert "Budget for <b>Dune &amp; &lt;Co&gt;</b> — which theatre?" in picker["text"]
    assert _button_texts(picker["reply_markup"]) == [
        "Broadway Cinemas · any price (default)", "Miraj Cinemas: SRK Mall · up to ₹100 (default)",
    ]
    await botmod.on_rule(callback_update(bot, _data_for(picker["reply_markup"], "Miraj")), context)
    menu = bot.last("edit_message_text")
    assert "<b>Dune &amp; &lt;Co&gt; at Miraj Cinemas: SRK Mall</b>" in menu["text"]
    await botmod.on_rule(callback_update(bot, _data_for(menu["reply_markup"], "₹200")), context)
    assert store.favourites[1].movie_prices == (("ET1", 200),) and store.favourites[0].movie_prices == ()
    redraw = bot.last("edit_message_text")
    assert redraw["text"].startswith("Saved: <b>Dune &amp; &lt;Co&gt;</b> at <b>Miraj Cinemas: SRK Mall</b>: up to ₹200.")

    # the picker's movie menu goes back to the theatre's full movie list, this movie first
    await botmod.on_movie_budget(callback_update(bot, button.callback_data), context)
    await botmod.on_rule(callback_update(bot, _data_for(bot.last("send_message")["reply_markup"], "Broadway")), context)
    await botmod.on_rule(
        callback_update(bot, _data_for(bot.last("edit_message_text")["reply_markup"], "← Back to the movie list")),
        context,
    )
    assert _button_texts(bot.last("edit_message_text")["reply_markup"]) == [
        "All my movies · any price", "Dune & <Co> · any price (default)",
        "Mr Bhaarath · any price (default)", "← Back",
    ]

    # stale token and removed watch get a fresh /theatres list
    await botmod.on_movie_budget(callback_update(bot, f"{CB_MOVIE_BUDGET}:deadbeef"), context)
    assert bot.last("send_message")["text"].startswith(botmod.THEATRES_EXPIRED_TEXT)
    store.remove_movie("ET1")
    await botmod.on_movie_budget(callback_update(bot, button.callback_data), context)
    sent = bot.last("send_message")
    assert sent["text"].startswith("You're no longer watching <b>Dune &amp; &lt;Co&gt;</b>.")
    assert "1. Broadway Cinemas" in sent["text"]


async def test_watch_pick_without_favourites_has_no_budget_button():
    _, context, bot = make_env(poller=FakePoller())
    token = put_pending(context.chat_data, CB_WATCH, [MOVIE], provider="bookmyshow", city=CITY)
    await botmod.on_watch_pick(callback_update(bot, encode_callback(CB_WATCH, token, 0)), context)
    assert bot.last("send_message").get("reply_markup") is None


# --- admin: gate, dispatch, menus and admin commands ------------------------------------------

ADMIN_ID = 111
ADMIN_CONFIG = Config(telegram_token="t", admin_chat_id=ADMIN_ID)


def admin_env(config=ADMIN_CONFIG, store=None, poller=None):
    state, context, bot = make_env(store=store, config=config, poller=poller)
    botmod.reload_access(state)
    return state, context, bot


_update_ids = iter(range(1000, 10**6))


async def send(context, bot, text, chat_id=CHAT_ID, first_name="Asha", username="asha") -> bool:
    """Run a message through gate then dispatch, as the Application would. False if gate stopped it."""
    update = Update(update_id=next(_update_ids), message=_message(bot, chat_id, text, first_name, username))
    update.set_bot(bot)
    try:
        await botmod.gate(update, context)
    except ApplicationHandlerStop:
        return False
    await botmod.dispatch(update, context)
    return True


async def press(context, bot, data, chat_id=CHAT_ID) -> bool:
    """Run a button press through gate, then the handler build_app routes it to."""
    update = callback_update(bot, data, chat_id)
    try:
        await botmod.gate(update, context)
    except ApplicationHandlerStop:
        return False
    handlers = {
        botmod.CB_USERS: botmod.on_users_button,
        botmod.CB_COMMANDS: botmod.on_commands_button,
        botmod.CB_SETTINGS: botmod.on_settings_button,
        botmod.CB_ACCESS_REQUEST: botmod.on_access_request,
        botmod.CB_RULE: botmod.on_rule,
        botmod.CB_QUIET: botmod.on_quiet_button,
        botmod.CB_WATCH_PRICE: botmod.on_watch_price,
    }
    handler = handlers.get(data.split(":", 1)[0])
    if handler is not None:
        await handler(update, context)
    return True


def answers(bot) -> list[str]:
    return [kw.get("text") for name, kw in bot.calls if name == "answer_callback_query"]


def private(store: FakeStore) -> FakeStore:
    store.set_setting(access.ACCESS_MODE_KEY, access.ACCESS_PRIVATE)
    return store


async def test_gate_admin_always_passes_and_is_recorded():
    store = private(FakeStore())
    store.set_user_status(ADMIN_ID, access.USER_BLOCKED)  # can't lock the admin out
    state, context, bot = admin_env(store=store)
    assert await send(context, bot, "/admin", ADMIN_ID, "Owner", None)
    assert bot.texts()[-1].startswith("<b>Admin</b>")
    assert store.users[ADMIN_ID].name == "Owner"
    assert await press(context, bot, "as:mode:o", ADMIN_ID)


async def test_gate_blocked_is_denied_even_in_open_mode():
    store = FakeStore()
    store.set_user_status(CHAT_ID, access.USER_BLOCKED)
    state, context, bot = admin_env(store=store)
    assert state.mode == access.ACCESS_OPEN
    assert not await send(context, bot, "/list")
    assert not await send(context, bot, "hello")
    assert bot.texts() == [DENIED_TEXT]  # told once, and no request to the admin
    assert not await press(context, bot, "w:tok:0")
    assert answers(bot) == [None]
    assert botmod.chat_allowed(state, 5)  # everyone else is in


async def test_gate_denied_still_records_the_chat_and_survives_store_errors(caplog):
    store = FakeStore()
    def boom(*args):
        raise RuntimeError("db locked")
    store.touch_user = boom
    _, context, bot = admin_env(store=store)
    with caplog.at_level(logging.ERROR, logger="moviebot.bot"):
        assert await send(context, bot, "/list")
    assert "Could not record chat" in caplog.text
    assert bot.texts() == ["You're not watching anything. Use /watch <i>movie</i>."]


async def test_private_mode_asks_admin_once_a_day():
    store = private(FakeStore())
    state, context, bot = admin_env(store=store)
    assert not await send(context, bot, "/list", first_name="Asha <3")
    assert bot.calls[0][1]["text"] == botmod.ASKED_ADMIN_TEXT
    request = bot.calls[1][1]
    assert request["chat_id"] == ADMIN_ID
    assert request["text"] == "Asha &lt;3 (@asha) wants to use the bot."
    assert [[b.text for b in row] for row in request["reply_markup"].inline_keyboard] == [["✓ Allow", "✕ Block"]]
    assert _datas(request["reply_markup"]) == [f"ar:a:{CHAT_ID}", f"ar:b:{CHAT_ID}"]
    assert store.users[CHAT_ID].requested_at is not None

    # within 24 h: silence
    assert not await send(context, bot, "hello again")
    assert len(bot.calls) == 2
    # a day later: asked again
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
    store.users[CHAT_ID] = dataclasses.replace(store.users[CHAT_ID], requested_at=old)
    assert not await send(context, bot, "hello")  # Telegram now reports the name as "Asha"
    assert bot.texts("send_message")[-2:] == [botmod.ASKED_ADMIN_TEXT, "Asha (@asha) wants to use the bot."]


async def test_private_mode_without_admin_says_private_once():
    store = private(FakeStore())
    _, context, bot = admin_env(config=Config(telegram_token="t"), store=store)
    for _ in range(2):
        assert not await send(context, bot, "/list")
    assert bot.texts() == [DENIED_TEXT]


async def test_access_request_buttons_allow_or_block_and_refresh_cache():
    store = private(FakeStore())
    state, context, bot = admin_env(store=store)
    await send(context, bot, "/list")
    assert await press(context, bot, f"ar:a:{CHAT_ID}", ADMIN_ID)
    assert store.users[CHAT_ID].status == access.USER_ALLOWED and CHAT_ID in state.allowed
    assert bot.last("edit_message_text")["text"].startswith("Allowed Asha (@asha).")
    assert bot.last("send_message") == {"chat_id": CHAT_ID, "text": botmod.LET_IN_TEXT}
    assert await send(context, bot, "/list")
    assert bot.texts()[-1].startswith("You're not watching anything")

    assert await press(context, bot, f"ar:b:{CHAT_ID}", ADMIN_ID)
    assert CHAT_ID in state.blocked and CHAT_ID not in state.allowed
    assert bot.last("edit_message_text")["text"].startswith("Blocked Asha (@asha).")
    assert not await send(context, bot, "/list")
    # malformed, and the admin's own id
    await press(context, bot, "ar:x:1", ADMIN_ID)
    assert bot.last("edit_message_text")["text"] == botmod.STALE_BUTTON_TEXT
    await press(context, bot, f"ar:b:{ADMIN_ID}", ADMIN_ID)
    assert ADMIN_ID not in state.blocked


async def test_gate_unknown_and_admin_only_commands():
    store = FakeStore()
    store.set_command_override(CommandOverride("watch", admin_only=True))
    _, context, bot = admin_env(store=store)
    assert not await send(context, bot, "/nope")
    assert bot.texts()[-1] == botmod.UNKNOWN_COMMAND_TEXT
    for command in ("/admin", "/users", "/settings", "/watch Dune"):
        assert not await send(context, bot, command)
        assert bot.texts()[-1] == botmod.ADMIN_ONLY_TEXT
    # the admin may run the restricted user command
    assert await send(context, bot, "/watch", ADMIN_ID)
    assert bot.texts()[-1] == "Which movie? Use /watch <i>movie name</i>."
    assert await send(context, bot, "/start")  # always works


async def test_alias_dispatches_and_canonical_still_works():
    _, context, bot = admin_env()
    assert await send(context, bot, "/rename list mine", ADMIN_ID)  # args from dispatch
    assert bot.texts()[-1] == "Users now see /mine; /list still works too."
    for command in ("/mine", "/Mine@some_bot", "/list"):
        assert await send(context, bot, command)
        assert bot.texts()[-1] == "You're not watching anything. Use /watch <i>movie</i>."
    # an alias passes its words on as context.args
    assert await send(context, bot, "/rename city place", ADMIN_ID)
    assert await send(context, bot, "/place Bengaluru")
    assert bot.texts()[-1].startswith("City set to <b>Bengaluru</b>")


async def test_dispatch_ignores_updates_gate_did_not_approve():
    _, context, bot = admin_env()
    update = command_update(bot)
    await botmod.dispatch(update, context)  # gate never ran
    assert bot.calls == []


async def test_restricted_command_buttons_refused_for_non_admin():
    store = FakeStore()
    store.set_command_override(CommandOverride("theatres", admin_only=True))
    _, context, bot = admin_env(store=store)
    for data in ("r:tok:0:p", "mb:tok"):
        assert not await press(context, bot, data)
    assert answers(bot) == [botmod.ADMIN_ONLY_BUTTON_TEXT] * 2
    assert await press(context, bot, "w:tok:0")  # other buttons still work
    assert await press(context, bot, "r:tok:0:p", ADMIN_ID)


async def test_admin_buttons_refused_for_non_admin():
    store = FakeStore()
    state, context, bot = admin_env(store=store)
    for data in ("au:tok:0:b", "ac:tok:0:h", "as:0:1", "as:mode:p", f"ar:a:{CHAT_ID}"):
        assert not await press(context, bot, data)
    assert answers(bot) == [botmod.ADMIN_ONLY_BUTTON_TEXT] * 5
    assert store.overrides == {} and store.settings == {} and state.allowed == set()


async def test_no_admin_mode_admin_commands_off_and_startup_warning(caplog, tmp_path):
    _, context, bot = admin_env(config=Config(telegram_token="t"))
    assert not await send(context, bot, "/admin")
    assert bot.texts()[-1] == botmod.ADMIN_ONLY_TEXT
    with caplog.at_level(logging.WARNING, logger="moviebot.bot"):
        botmod.build_app(Config(telegram_token="123:dummy", db_path=str(tmp_path / "x.db")))
    [record] = [r for r in caplog.records if "ADMIN_CHAT_ID is not set" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert "copy your chat id from the 'started the bot' log line into .env" in record.getMessage()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="moviebot.bot"):
        botmod.build_app(Config(telegram_token="123:dummy", db_path=str(tmp_path / "x.db"), admin_chat_id=1))
    assert "ADMIN_CHAT_ID is not set" not in caplog.text


def _menu_overrides() -> dict[str, CommandOverride]:
    return {
        "cinemas": CommandOverride("cinemas", hidden=True),
        "check": CommandOverride("check", admin_only=True),
        "watch": CommandOverride("watch", alias="follow", description="Follow a movie"),
    }


async def test_refresh_menus_user_and_admin_scopes():
    state, _, bot = admin_env()
    state.overrides = _menu_overrides()
    await botmod.refresh_menus(bot, state)
    user_call, admin_call = [kw for name, kw in bot.calls if name == "set_my_commands"]
    assert user_call["scope"] == BotCommandScopeDefault()
    assert admin_call["scope"] == BotCommandScopeChat(ADMIN_ID)
    user = {c.command: c.description for c in user_call["commands"]}
    admin = {c.command: c.description for c in admin_call["commands"]}
    assert "cinemas" not in user and "check" not in user and "admin" not in user
    assert user["follow"] == "Follow a movie" and "watch" not in user
    assert "cinemas" not in admin and admin["check"].startswith("🔒 ")
    assert all(spec.name in admin for spec in access.ADMIN_COMMANDS)

    no_admin = BotState(Config(telegram_token="t"))
    bot = FakeBot()
    await botmod.refresh_menus(bot, no_admin)
    [(name, kw)] = bot.calls
    assert kw["scope"] == BotCommandScopeDefault()


async def test_help_for_user_and_admin():
    state, context, bot = admin_env()
    state.overrides = _menu_overrides()
    await botmod.cmd_help(command_update(bot), context)
    user_text = bot.texts()[-1]
    assert "/follow - Follow a movie" in user_text and "/watch -" not in user_text
    assert "/cinemas -" not in user_text and "/check -" not in user_text and "/admin" not in user_text
    await botmod.cmd_help(command_update(bot, ADMIN_ID), context)
    admin_text = bot.texts()[-1]
    assert "/check - 🔒 Check your movies right now" in admin_text
    assert "/cinemas -" not in admin_text
    assert "<b>Admin</b>" in admin_text and "/settings - Admin: how often the bot checks" in admin_text
    assert help_text() == help_text({}, for_admin=False) and "/admin" not in help_text()


def _users_store(count: int) -> FakeStore:
    store = FakeStore()
    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for i in range(count):
        seen = (base + timedelta(days=i)).isoformat()
        store.users[1000 + i] = UserRecord(1000 + i, f"User {i}", f"u{i}" if i % 2 else None, access.USER_UNKNOWN, seen, seen, active_watches=i % 3)
    seen = (base + timedelta(days=count)).isoformat()
    store.users[ADMIN_ID] = UserRecord(ADMIN_ID, "Owner", None, access.USER_UNKNOWN, seen, seen)
    return store


async def test_users_paging_buttons_and_chat_ids():
    store = _users_store(10)  # 11 rows with the admin: two pages
    state, context, bot = admin_env(store=store)
    await botmod.cmd_users(command_update(bot, ADMIN_ID), context)
    sent = bot.last("send_message")
    text, rows = sent["text"], sent["reply_markup"].inline_keyboard
    assert "<b>Users</b> (11) · page 1 of 2" in text
    assert "1. <b>Owner</b> · 👑 admin" in text  # newest first; the admin has no buttons
    assert "2. <b>User 9</b> (@u9) · ❔ unknown" in text and "<code>1009</code>" in text
    assert "0 watches · last seen 10 Dec 2026" in text
    assert "9. " not in text  # 8 per page
    assert len(rows) == 8  # 7 users with buttons + navigation
    assert [b.text for b in rows[0]] == ["2. Allow", "Block", "Reset"]
    assert [b.text for b in rows[-1]] == ["Next ›"]
    assert all(len(d.encode()) <= CALLBACK_DATA_LIMIT for d in _datas(sent["reply_markup"]))
    assert all(f"<code>{ADMIN_ID}</code>" in text for _ in [0])

    await press(context, bot, rows[-1][0].callback_data, ADMIN_ID)
    page2 = bot.last("edit_message_text")
    assert "page 2 of 2" in page2["text"] and "9. <b>User 2</b>" in page2["text"] and "11. <b>User 0</b>" in page2["text"]
    rows2 = page2["reply_markup"].inline_keyboard
    assert [b.text for b in rows2[-1]] == ["‹ Prev"] and len(rows2) == 4

    # Block User 1 (row 10, the second on page 2): stored, cached, redrawn on the same page
    await press(context, bot, rows2[1][1].callback_data, ADMIN_ID)
    assert store.users[1001].status == access.USER_BLOCKED and 1001 in state.blocked
    redraw = bot.last("edit_message_text")
    assert redraw["text"].startswith("User 1 (@u1): ⛔ blocked.")
    assert "page 2 of 2" in redraw["text"] and "10. <b>User 1</b> (@u1) · ⛔ blocked" in redraw["text"]
    assert redraw["reply_markup"].inline_keyboard[1][1].text == "✓ Block"
    rows2 = redraw["reply_markup"].inline_keyboard
    await press(context, bot, rows2[1][0].callback_data, ADMIN_ID)  # Allow
    assert 1001 in state.allowed and 1001 not in state.blocked
    rows2 = bot.last("edit_message_text")["reply_markup"].inline_keyboard
    await press(context, bot, rows2[1][2].callback_data, ADMIN_ID)  # Reset
    assert store.users[1001].status == access.USER_UNKNOWN and 1001 not in state.allowed

    # old buttons are retired after a redraw
    await press(context, bot, rows[0][1].callback_data, ADMIN_ID)
    assert bot.last("edit_message_text")["text"].startswith(botmod.LIST_EXPIRED_TEXT)
    assert store.users[1009].status == access.USER_UNKNOWN

    # nobody else sees chat ids
    bot.calls.clear()
    assert not await send(context, bot, "/users")
    await botmod.cmd_help(command_update(bot), context)
    assert not any(str(uid) in t for t in bot.texts() for uid in store.users)


async def test_allow_and_deny_commands():
    state, context, bot = admin_env()
    for command in ("/allow", "/allow abc", "/allow 1 2", "/deny 12x"):
        await send(context, bot, command, ADMIN_ID)
        assert bot.texts()[-1].startswith("Use /")
    await send(context, bot, f"/deny {ADMIN_ID}", ADMIN_ID)
    assert "your own chat id" in bot.texts()[-1] and ADMIN_ID not in state.blocked
    await send(context, bot, "/allow 555", ADMIN_ID)
    assert bot.texts()[-1] == "Allowed <code>555</code>." and 555 in state.allowed
    await send(context, bot, "/deny -100123", ADMIN_ID)
    assert bot.texts()[-1] == "Blocked <code>-100123</code>." and -100123 in state.blocked
    await send(context, bot, f"/deny {CHAT_ID}")  # Asha is seen first
    await send(context, bot, f"/deny {CHAT_ID}", ADMIN_ID)
    assert bot.texts()[-1] == f"Blocked Asha (@asha) (<code>{CHAT_ID}</code>)."


async def test_access_open_to_private_allows_existing_users():
    store = _users_store(3)
    store.set_user_status(1001, access.USER_BLOCKED)
    state, context, bot = admin_env(store=store)
    await send(context, bot, "/access", ADMIN_ID)
    sent = bot.last("send_message")
    assert "<b>Access</b>: open" in sent["text"]
    assert _datas(sent["reply_markup"]) == ["as:mode:o", "as:mode:p"]
    assert _button_texts(sent["reply_markup"]) == ["✓ Open", "Private"]

    await send(context, bot, "/access private", ADMIN_ID)
    assert bot.texts()[-1] == "The bot is now private. 2 existing users were allowed; block anyone with /users."
    assert state.mode == access.ACCESS_PRIVATE and store.settings[access.ACCESS_MODE_KEY] == "private"
    assert store.users[1000].status == store.users[1002].status == access.USER_ALLOWED
    assert store.users[1001].status == access.USER_BLOCKED
    assert store.users[ADMIN_ID].status == access.USER_UNKNOWN  # the admin needs no entry
    assert state.allowed == {1000, 1002}

    await press(context, bot, "as:mode:o", ADMIN_ID)
    assert state.mode == access.ACCESS_OPEN
    assert bot.last("edit_message_text")["text"].startswith("The bot is now open")
    store.users[1003] = UserRecord(1003, None, None, access.USER_UNKNOWN, "2026-12-01T00:00:00+00:00", "2026-12-01T00:00:00+00:00")
    await press(context, bot, "as:mode:p", ADMIN_ID)
    assert "1 existing user was allowed" in bot.last("edit_message_text")["text"]
    await send(context, bot, "/access closed", ADMIN_ID)
    assert bot.texts()[-1].startswith("Use /access open or /access private")


def _button(markup, label: str) -> str:
    return _data_for(markup, label)


async def test_commands_toggles_reset_and_reset_all():
    store = FakeStore()
    state, context, bot = admin_env(store=store)
    await send(context, bot, "/commands", ADMIN_ID)
    sent = bot.last("send_message")
    rows = sent["reply_markup"].inline_keyboard
    assert len(rows) == len(access.USER_COMMANDS) + 1
    assert [b.text for b in rows[1]] == ["2. Hide", "🔒 Admin only", "Reset"]
    help_row = rows[[s.name for s in access.USER_COMMANDS].index("help")]
    # help can't be hidden or restricted, so it only gets a Reset button
    help_index = [s.name for s in access.USER_COMMANDS].index("help")
    assert [b.text for b in help_row] == [f"{help_index + 1}. Reset"]
    assert [b.text for b in rows[-1]] == ["Reset all"]
    assert "/rename" in sent["text"] and "/describe" in sent["text"]

    await press(context, bot, rows[1][0].callback_data, ADMIN_ID)  # hide watch
    assert store.overrides["watch"].hidden and state.overrides["watch"].hidden
    edit = bot.last("edit_message_text")
    assert edit["text"].startswith("/watch is hidden from menus and /help.")
    assert "2. /watch - Watch a movie: /watch Dune · hidden" in edit["text"]
    menus = [kw for name, kw in bot.calls if name == "set_my_commands"]
    assert "watch" not in [c.command for c in menus[-2]["commands"]]

    rows = edit["reply_markup"].inline_keyboard
    assert [b.text for b in rows[1]] == ["2. Show", "🔒 Admin only", "Reset"]
    await press(context, bot, rows[1][1].callback_data, ADMIN_ID)  # admin only
    assert store.overrides["watch"] == CommandOverride("watch", hidden=True, admin_only=True)
    edit = bot.last("edit_message_text")
    assert "· hidden, 🔒 admin only" in edit["text"]
    rows = edit["reply_markup"].inline_keyboard
    assert rows[1][1].text == "Everyone"
    await press(context, bot, rows[1][2].callback_data, ADMIN_ID)  # reset
    assert "watch" not in store.overrides and "watch" not in state.overrides

    rows = bot.last("edit_message_text")["reply_markup"].inline_keyboard
    await press(context, bot, rows[0][0].callback_data, ADMIN_ID)  # hide city
    rows = bot.last("edit_message_text")["reply_markup"].inline_keyboard
    await press(context, bot, rows[2][1].callback_data, ADMIN_ID)  # list admin-only
    assert set(store.overrides) == {"city", "list"}
    rows = bot.last("edit_message_text")["reply_markup"].inline_keyboard
    await press(context, bot, rows[-1][0].callback_data, ADMIN_ID)
    assert store.overrides == {} and state.overrides == {}
    assert bot.last("edit_message_text")["text"].startswith("Every command is back to how it was built (2 edits undone).")

    # a retired list redraws instead of acting
    await press(context, bot, rows[0][0].callback_data, ADMIN_ID)
    assert bot.last("edit_message_text")["text"].startswith(botmod.LIST_EXPIRED_TEXT)
    assert store.overrides == {}


async def test_rename_validation_and_merge():
    store = FakeStore()
    store.set_command_override(CommandOverride("watch", description="Follow a movie", hidden=True))
    state, context, bot = admin_env(store=store)
    cases = {
        "/rename watch": "Use /rename",
        "/rename nope x": "I don't know /nope.",
        "/rename admin boss": "/admin can't be changed.",
        "/rename watch city": "/city is already a command.",
        "/rename watch Bad-Name": "Command names can use only",
    }
    for command, reply in cases.items():
        await send(context, bot, command, ADMIN_ID)
        assert bot.texts()[-1].startswith(reply), command
    await send(context, bot, "/rename watch follow", ADMIN_ID)
    assert bot.texts()[-1] == "Users now see /follow; /watch still works too."
    assert store.overrides["watch"] == CommandOverride("watch", "follow", "Follow a movie", hidden=True)
    assert state.overrides == store.overrides
    assert [name for name, _ in bot.calls].count("set_my_commands") == 2
    await send(context, bot, "/rename list follow", ADMIN_ID)
    assert bot.texts()[-1] == "/follow is already the new name of /watch."
    await send(context, bot, "/rename follow track", ADMIN_ID)  # by its current alias
    assert store.overrides["watch"].alias == "track"
    await send(context, bot, "/rename track reset", ADMIN_ID)
    assert bot.texts()[-1] == "/watch has its original name again."
    assert store.overrides["watch"] == CommandOverride("watch", None, "Follow a movie", hidden=True)
    await send(context, bot, "/rename list list", ADMIN_ID)  # the canonical name also clears it
    assert "list" not in store.overrides


async def test_describe_set_and_reset():
    store = FakeStore()
    store.set_command_override(CommandOverride("watch", alias="follow"))
    state, context, bot = admin_env(store=store)
    await send(context, bot, "/describe watch", ADMIN_ID)
    assert bot.texts()[-1].startswith("Use /describe")
    await send(context, bot, "/describe follow   Get   an alert <now>", ADMIN_ID)
    assert bot.texts()[-1] == "/follow now reads: Get an alert &lt;now&gt;"
    assert store.overrides["watch"] == CommandOverride("watch", "follow", "Get an alert <now>")
    menus = [kw for name, kw in bot.calls if name == "set_my_commands"]
    assert ("follow", "Get an alert <now>") in [(c.command, c.description) for c in menus[-2]["commands"]]
    await send(context, bot, "/describe watch " + "x" * 300, ADMIN_ID)
    assert bot.texts()[-1] == "Telegram allows at most 256 characters."
    await send(context, bot, "/describe watch reset", ADMIN_ID)
    assert bot.texts()[-1] == "/follow has its original text again: Watch a movie: /watch Dune"
    assert store.overrides["watch"] == CommandOverride("watch", alias="follow")


async def test_settings_store_and_reschedule():
    store = FakeStore()
    poller = SimpleNamespace(window_interval=180.0)
    config = Config(telegram_token="t", admin_chat_id=ADMIN_ID, poll_interval_minutes=10, window_check_minutes=3)
    state, context, bot = admin_env(config=config, store=store, poller=poller)
    jobs = context.job_queue
    old_poll = jobs.run_repeating(botmod.poll_job, 600, 15, botmod.POLL_JOB)
    old_window = jobs.run_repeating(botmod.window_job, 180, 60, botmod.WINDOW_JOB)

    await send(context, bot, "/settings", ADMIN_ID)
    sent = bot.last("send_message")
    assert "Check for openings every</b>: 10 min (from .env)" in sent["text"]
    assert "Near-showtime check every</b>: 3 min (from .env)" in sent["text"]
    assert "🔄 ✓ Use .env value (10 min)" in _button_texts(sent["reply_markup"])

    await press(context, bot, _button(sent["reply_markup"], "🔄 5 min"), ADMIN_ID)
    assert store.settings["poll_interval_minutes"] == "5"
    assert old_poll.removed and not old_window.removed
    [poll] = jobs.get_jobs_by_name(botmod.POLL_JOB)
    assert (poll.interval, poll.first, poll.callback) == (300, 15, botmod.poll_job)
    edit = bot.last("edit_message_text")
    assert edit["text"].startswith("Saved: check for openings every 5 min. Applied now.")
    assert "5 min (set here; .env says 10 min)" in edit["text"]
    assert "🔄 ✓ 5 min" in _button_texts(edit["reply_markup"])

    await press(context, bot, _button(edit["reply_markup"], "⏱ 10 min"), ADMIN_ID)
    assert store.settings["window_check_minutes"] == "10" and old_window.removed
    [window] = jobs.get_jobs_by_name(botmod.WINDOW_JOB)
    assert (window.interval, window.first, window.callback) == (600, 5, botmod.window_job)
    assert poller.window_interval == 600

    await press(context, bot, "as:1:d", ADMIN_ID)
    assert "window_check_minutes" not in store.settings
    [window] = jobs.get_jobs_by_name(botmod.WINDOW_JOB)
    assert window.interval == 180 and poller.window_interval == 180
    await press(context, bot, "as:0:99", ADMIN_ID)
    assert bot.last("edit_message_text")["text"].startswith(botmod.STALE_BUTTON_TEXT)
    assert store.settings == {"poll_interval_minutes": "5"}
    # /admin shows where each value comes from
    await send(context, bot, "/admin", ADMIN_ID)
    overview = bot.texts()[-1]
    assert "🔄 Check for openings every: 5 min (set here)" in overview
    assert "⏱ Near-showtime check every: 3 min (from .env)" in overview
    assert "/users" in overview and "/access" in overview and "/commands" in overview and "/settings" in overview


def test_setting_value_uses_env_when_nothing_valid_is_stored():
    store = FakeStore()
    state = BotState(Config(telegram_token="t", poll_interval_minutes=12))
    state.store = store
    assert botmod.setting_value(state, access.POLL_INTERVAL) == (12, False)
    store.settings["poll_interval_minutes"] = "1"  # below the spec's bounds
    assert botmod.setting_value(state, access.POLL_INTERVAL) == (12, False)
    store.settings["poll_interval_minutes"] = "12"  # same number, but set here
    assert botmod.setting_value(state, access.POLL_INTERVAL) == (12, True)


async def test_admin_overview_counts():
    store = _users_store(4)
    now = datetime.now(timezone.utc)
    store.set_user_status(1000, access.USER_ALLOWED)
    store.set_user_status(1001, access.USER_BLOCKED)
    store.users[1002] = dataclasses.replace(store.users[1002], requested_at=(now - timedelta(days=1)).isoformat())
    store.users[1003] = dataclasses.replace(store.users[1003], requested_at=(now - timedelta(days=9)).isoformat())
    store.set_command_override(CommandOverride("watch", alias="follow"))
    _, context, bot = admin_env(store=store)
    await send(context, bot, "/admin", ADMIN_ID)
    text = bot.texts()[-1]
    assert "Access: open" in text
    assert "Users: 4 (1 allowed, 1 blocked, 2 unknown); 1 access request in the last 7 days." in text
    assert "Edited commands: 1." in text


def test_admin_callbacks_fit_and_are_reserved():
    token = new_token()
    datas = [encode_callback(botmod.CB_USERS, token, 9999, a) for a in "abrp"]
    datas += [encode_callback(botmod.CB_COMMANDS, token, 9, a) for a in "harx"]
    datas += [encode_callback(botmod.CB_SETTINGS, 1, "d"), encode_callback(botmod.CB_ACCESS_REQUEST, "b", -1001234567890123)]
    for data in datas:
        assert len(data.encode()) <= CALLBACK_DATA_LIMIT
        assert access.callback_command(data) == access.ADMIN


async def test_post_init_wires_cache_poller_jobs_and_menus(monkeypatch):
    store = private(FakeStore())
    store.set_user_status(5, access.USER_ALLOWED)
    store.set_user_status(6, access.USER_BLOCKED)
    store.settings["poll_interval_minutes"] = "20"
    store.settings["window_check_minutes"] = "5"
    monkeypatch.setattr(botmod, "Store", lambda path: store)
    monkeypatch.setattr(botmod, "build_providers", lambda data_dir=None: {"bookmyshow": FakeProvider()})
    config = Config(telegram_token="t", admin_chat_id=ADMIN_ID, allowed_chat_ids=frozenset({7}))
    state = BotState(config)
    bot = FakeBot()
    application = SimpleNamespace(bot_data={"state": state}, bot=bot, job_queue=FakeJobQueue())
    await botmod.post_init(application)

    assert isinstance(state.poller, Poller) and state.poller.window_interval == 300
    can_notify = state.poller.can_notify
    assert can_notify(ADMIN_ID) and can_notify(5) and can_notify(7)
    assert not can_notify(6) and not can_notify(8)  # blocked; unknown in private mode
    [poll] = application.job_queue.get_jobs_by_name(botmod.POLL_JOB)
    [window] = application.job_queue.get_jobs_by_name(botmod.WINDOW_JOB)
    assert (poll.interval, poll.first) == (1200, botmod.FIRST_POLL_DELAY_SECONDS)
    assert (window.interval, window.first) == (300, botmod.FIRST_WINDOW_DELAY_SECONDS)
    scopes = [kw["scope"] for name, kw in bot.calls if name == "set_my_commands"]
    assert scopes == [BotCommandScopeDefault(), BotCommandScopeChat(ADMIN_ID)]
    # the cache follows admin changes
    store.set_user_status(8, access.USER_ALLOWED)
    botmod.reload_access(state)
    assert can_notify(8)


def test_build_app_schedules_env_intervals_and_reschedules(tmp_path):
    config = Config(
        telegram_token="123:dummy", db_path=str(tmp_path / "x.db"), admin_chat_id=ADMIN_ID,
        poll_interval_minutes=10, window_check_minutes=3,
    )
    app = botmod.build_app(config)
    [poll] = app.job_queue.get_jobs_by_name(botmod.POLL_JOB)
    [window] = app.job_queue.get_jobs_by_name(botmod.WINDOW_JOB)
    assert poll.job.trigger.interval == timedelta(minutes=10)
    assert window.job.trigger.interval == timedelta(minutes=3)
    state = app.bot_data["state"]
    state.store = FakeStore()
    state.store.settings["poll_interval_minutes"] = "30"
    assert botmod.apply_setting(app.job_queue, state, access.POLL_INTERVAL) == 30
    [poll] = app.job_queue.get_jobs_by_name(botmod.POLL_JOB)
    assert poll.job.trigger.interval == timedelta(minutes=30)
    # one MessageHandler serves every command, aliases included
    handlers = app.handlers[0]
    assert sum(isinstance(h, botmod.MessageHandler) for h in handlers) == 1


def test_real_poller_accepts_can_notify():
    poller = Poller(FakeStore(), {}, None, None, window_interval=60, can_notify=lambda chat_id: chat_id != 6)
    assert poller.can_notify(5) and not poller.can_notify(6)


def test_provider_down_text_explains_blocks():
    from moviebot.providers.base import ProviderBlocked

    blocked = botmod.provider_down_text("BookMyShow", ProviderBlocked("regions: blocked by Cloudflare"))
    assert "blocking requests from the server" in blocked and "admin" in blocked
    plain = botmod.provider_down_text("BookMyShow", ProviderError("HTTP 500"))
    assert plain == botmod.provider_down_text("BookMyShow")
    assert "isn't responding" in plain


async def test_city_command_says_when_blocked():
    from moviebot.providers.base import ProviderBlocked

    class BlockedProvider(FakeProvider):
        async def find_city(self, query):
            raise ProviderBlocked("regions: blocked by Cloudflare challenge (HTTP 403)")

    _, context, bot = make_env(provider=BlockedProvider())
    context.args = ["chennai"]
    await botmod.cmd_city(command_update(bot), context)
    assert "blocking requests from the server" in bot.texts()[-1]


def test_data_dir_for(tmp_path):
    assert botmod.data_dir_for(":memory:") is None
    assert botmod.data_dir_for("") is None
    assert botmod.data_dir_for(str(tmp_path / "moviebot.db")) == str(tmp_path)


# --- screen-format filter UI --------------------------------------------------------------------


def test_format_menu_marks_and_encodes():
    text, markup = format_menu("tok", 0, FavouriteTheatre(MIRAJ))
    assert "Which screen formats at this theatre?" in text and "ATMOS also covers" in text
    assert _button_texts(markup) == [
        "✓ Any format", "IMAX", "ATMOS", "4DX", "LASER", "GOLD", "← Back"]
    assert _datas(markup) == [
        f"r:tok:0:sf:{i}" for i in range(len(FORMAT_CHOICES))] + ["r:tok:0:b"]

    # the chosen ones are ticked, and "Any format" no longer is
    _, markup = format_menu("tok", 0, FavouriteTheatre(MIRAJ, formats=("IMAX", "GOLD")))
    labels = _button_texts(markup)
    assert labels[0] == "Any format" and "✓ IMAX" in labels and "✓ GOLD" in labels
    assert sum(t.startswith("✓") for t in labels) == 2


async def test_format_toggle_round_trip():
    """Multi-select: a tap toggles one format and stays in the menu."""
    store, context, bot, tap = _budget_env()
    await botmod.cmd_theatres(command_update(bot), context)
    menu = await tap("1. 🎬 Format", "send_message")
    assert "Which screen formats" in menu["text"]

    after = await tap("IMAX")
    assert store.favourites[0].formats == ("IMAX",)
    assert "✓ IMAX" in _button_texts(after["reply_markup"])  # still in the menu
    assert "Which screen formats" in after["text"]

    # a second format adds to the first, in menu order
    after = await tap("GOLD")
    assert store.favourites[0].formats == ("IMAX", "GOLD")
    # tapping it again turns it off
    after = await tap("✓ GOLD")
    assert store.favourites[0].formats == ("IMAX",)
    # "Any format" clears everything
    after = await tap("Any format")
    assert store.favourites[0].formats == ()
    assert _button_texts(after["reply_markup"])[0] == "✓ Any format"

    # ← Back returns to /theatres
    back = await tap("← Back")
    assert "<b>Your theatres in Bengaluru</b>" in back["text"]


async def test_format_menu_on_a_removed_favourite():
    store, context, bot, tap = _budget_env()
    await botmod.cmd_theatres(command_update(bot), context)
    await tap("1. 🎬 Format", "send_message")
    data = _data_for(bot.last("edit_message_text")["reply_markup"], "IMAX")
    store.favourites = []
    await botmod.on_rule(callback_update(bot, data), context)
    assert bot.last("edit_message_text")["text"].startswith(
        "<b>Miraj Cinemas: SRK Mall</b> is no longer one of your theatres.")


def test_theatres_list_shows_the_format_rule():
    fav = FavouriteTheatre(MIRAJ, max_price=200, formats=("IMAX",))
    assert "1. Miraj Cinemas: SRK Mall: IMAX · up to ₹200 · when bookings open" in (
        theatres_list_text(CITY, [fav], {}))


# --- quiet hours UI -------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "expected"), [
    (["22:00", "08:00"], (1320, 480)),
    (["2200", "0800"], (1320, 480)),
    (["22:00-08:00"], (1320, 480)),
    (["22:00", "to", "08:00"], (1320, 480)),
    (["9:30", "17:00"], (570, 1020)),
    (["25:00", "08:00"], None),
    (["22:00", "60:99"], None),
    (["bogus"], None),
    (["22:00"], None),
    ([], None),
])
def test_parse_quiet_args(args, expected):
    assert parse_quiet_args(args) == expected


def test_quiet_labels():
    assert quiet_time_label(1320) == "10:00 PM"
    assert quiet_time_label(0) == "12:00 AM" and quiet_time_label(720) == "12:00 PM"
    assert quiet_time_label(570) == "9:30 AM"
    assert quiet_window_label((1320, 480)) == "10:00 PM to 8:00 AM"
    assert quiet_window_label(None) == "off"


async def test_quiet_command_shows_sets_and_clears():
    store = FakeStore()
    _, context, bot = make_env(store=store)

    await botmod.cmd_quiet(command_update(bot), context)
    shown = bot.last("send_message")
    assert "Now: off." in shown["text"] and "never held" in shown["text"]
    assert _button_texts(shown["reply_markup"]) == [
        "✓ Off", "10 PM – 8 AM", "11 PM – 7 AM", "Midnight – 6 AM"]

    context.args = ["22:00", "08:00"]
    await botmod.cmd_quiet(command_update(bot), context)
    assert store.quiet[CHAT_ID] == (1320, 480)
    assert "Quiet hours set: 10:00 PM to 8:00 AM" in bot.texts()[-1]

    context.args = []
    await botmod.cmd_quiet(command_update(bot), context)
    assert "Now: 10:00 PM to 8:00 AM (Indian time)." in bot.texts()[-1]

    context.args = ["off"]
    await botmod.cmd_quiet(command_update(bot), context)
    assert CHAT_ID not in store.quiet
    assert "Quiet hours are off." in bot.texts()[-1]


async def test_quiet_command_rejects_bad_input():
    store = FakeStore()
    _, context, bot = make_env(store=store)
    for args in (["25:00", "08:00"], ["nonsense"], ["22:00"]):
        context.args = args
        await botmod.cmd_quiet(command_update(bot), context)
        assert "Use /quiet" in bot.texts()[-1], args
        assert CHAT_ID not in store.quiet
    # a window that starts and ends at the same minute gets the store's own message
    context.args = ["08:00", "08:00"]
    await botmod.cmd_quiet(command_update(bot), context)
    assert "same minute" in bot.texts()[-1] and CHAT_ID not in store.quiet


async def test_quiet_preset_buttons():
    store = FakeStore()
    _, context, bot = make_env(store=store)
    await botmod.cmd_quiet(command_update(bot), context)
    data = _data_for(bot.last("send_message")["reply_markup"], "10 PM")

    await botmod.on_quiet_button(callback_update(bot, data), context)
    assert store.quiet[CHAT_ID] == (1320, 480)
    edited = bot.last("edit_message_text")
    assert "Quiet hours set: 10:00 PM to 8:00 AM" in edited["text"]
    assert "✓ 10 PM – 8 AM" in _button_texts(edited["reply_markup"])

    off = _data_for(edited["reply_markup"], "Off")
    await botmod.on_quiet_button(callback_update(bot, off), context)
    assert CHAT_ID not in store.quiet
    assert "Quiet hours are off." in bot.last("edit_message_text")["text"]

    # a malformed or out-of-range index is refused, leaving the setting alone
    store.quiet[CHAT_ID] = (1320, 480)
    for bad in (f"{CB_QUIET}:9", f"{CB_QUIET}:x", CB_QUIET):
        await botmod.on_quiet_button(callback_update(bot, bad), context)
        assert bot.last("edit_message_text")["text"] == botmod.STALE_BUTTON_TEXT
        assert store.quiet[CHAT_ID] == (1320, 480)


async def test_quiet_is_a_normal_user_command():
    """It routes through gate/dispatch and the admin can restrict it like any other."""
    store = FakeStore()
    state, context, bot = make_env(store=store)
    assert await send(context, bot, "/quiet 23:00 07:00") is True
    assert store.quiet[CHAT_ID] == (1380, 420)
    assert access.callback_command(f"{CB_QUIET}:1") == "quiet"
    restricted = {"quiet": CommandOverride("quiet", admin_only=True)}
    assert not access.callback_allowed(f"{CB_QUIET}:1", restricted, is_admin=False)
    assert access.callback_allowed(f"{CB_QUIET}:1", restricted, is_admin=True)
