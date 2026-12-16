from __future__ import annotations

import dataclasses
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User

from moviebot import bot as botmod
from moviebot.bot import (
    CALLBACK_DATA_LIMIT,
    CB_CITY,
    CB_MOVIE_BUDGET,
    CB_REMOVE,
    CB_RULE,
    CB_THEATRE,
    CB_WATCH,
    COMMANDS,
    DENIED_TEXT,
    MAX_BUDGET_LINES,
    MAX_CHOICES,
    MAX_PENDING_PER_CHAT,
    MOVIE_PRICE_CHOICES,
    PENDING_TTL_SECONDS,
    PRICE_CHOICES,
    PRICE_NOTE,
    RULE_BACK,
    RULE_DEFAULT_MENU,
    RULE_MOVIE_MENU,
    RULE_PRICE_MENU,
    RULE_REMOVE,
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
    get_pending,
    help_text,
    is_allowed,
    movie_label,
    movie_list_menu,
    movie_price_menu,
    movies_messages,
    new_token,
    price_menu,
    put_pending,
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
from moviebot.models import City, CityMovies, FavouriteTheatre, Movie, Theatre, Watch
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
    datas = [encode_rule(token, last, a) for a in (RULE_PRICE_MENU, RULE_TIMING_MENU, RULE_REMOVE, RULE_BACK)]
    datas += [encode_rule(token, last, RULE_SET_PRICE, i) for i in range(len(PRICE_CHOICES))]
    datas += [encode_rule(token, last, RULE_SET_TIMING, i) for i in range(len(TIMING_CHOICES))]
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
    kinds = [CB_CITY, CB_WATCH, CB_REMOVE, CB_THEATRE, CB_RULE]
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


def test_is_allowed():
    open_cfg = Config(telegram_token="t")
    assert is_allowed(open_cfg, 5)
    cfg = Config(telegram_token="t", admin_chat_id=1, allowed_chat_ids=frozenset({2}))
    assert is_allowed(cfg, 1) and is_allowed(cfg, 2)
    assert not is_allowed(cfg, 3) and not is_allowed(cfg, None)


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
    assert [b.text for b in markup.inline_keyboard[1]] == ["2. ₹ Price", "2. ⏱ Timing", "2. ✕ Remove"]
    assert [b.callback_data for b in markup.inline_keyboard[1]] == ["r:tok:1:p", "r:tok:1:m", "r:tok:1:x"]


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
    names = [name for name, _ in COMMANDS]
    for name in ("addtheatre", "theatres", "cinemas", "movies", "check", "watch", "city"):
        assert name in names
    assert all(len(desc) <= 256 and name.islower() for name, desc in COMMANDS)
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

    def get_user_city(self, chat_id, provider):
        return self.city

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


def make_env(store=None, provider=None, poller=None, config=None):
    state = BotState(config or Config(telegram_token="t"))
    state.store = store or FakeStore()
    state.providers = {"bookmyshow": provider or FakeProvider()}
    state.poller = poller
    context = SimpleNamespace(bot_data={"state": state}, chat_data={}, args=[])
    return state, context, FakeBot()


def _message(bot: FakeBot, chat_id: int = CHAT_ID, text: str = "/x") -> Message:
    chat = Chat(id=chat_id, type="private", first_name="Asha", username="asha")
    user = User(id=chat_id, is_bot=False, first_name="Asha", username="asha")
    msg = Message(message_id=1, date=datetime.now(timezone.utc), chat=chat, from_user=user, text=text)
    msg.set_bot(bot)
    return msg


def command_update(bot: FakeBot, chat_id: int = CHAT_ID) -> Update:
    update = Update(update_id=1, message=_message(bot, chat_id))
    update.set_bot(bot)
    return update


def callback_update(bot: FakeBot, data: str) -> Update:
    msg = _message(bot)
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
    assert [b.text for b in row] == ["₹ Price", "⏱ Timing", "✕ Remove"]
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


async def test_watch_pick_confirms_from_favourite_rules():
    store = FakeStore(favourites=[FavouriteTheatre(BROADWAY), FavouriteTheatre(MIRAJ, 200, 45)])
    poller = FakePoller()
    _, context, bot = make_env(store=store, poller=poller)
    token = put_pending(context.chat_data, CB_WATCH, [MOVIE], provider="bookmyshow", city=CITY)
    await botmod.on_watch_pick(callback_update(bot, encode_callback(CB_WATCH, token, 0)), context)
    assert poller.checked == [[1]]
    assert bot.texts("edit_message_text")[-1] == "Watching <b>Dune &amp; &lt;Co&gt;</b> in Bengaluru."
    assert bot.texts("send_message")[-1] == watch_confirmation(MOVIE.title, CITY, store.favourites)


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
    sent = bot.last("send_message")
    assert sent["text"] == watch_confirmation(MOVIE.title, CITY, store.favourites, MOVIE.id)
    [[button]] = sent["reply_markup"].inline_keyboard
    assert button.text == "₹ Set budget for this movie"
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
