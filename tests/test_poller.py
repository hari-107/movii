from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from moviebot.models import (
    AVAILABILITY_ALMOST_FULL,
    AVAILABILITY_FILLING_FAST,
    BookingStatus,
    City,
    FavouriteTheatre,
    Movie,
    PriceBand,
    Show,
    Target,
    Theatre,
    VenueShows,
    Watch,
    format_ok,
)
from moviebot.poller import (
    CITY_ALERT,
    FAILURE_ALERT_THRESHOLD,
    FINAL,
    SHOW_ALERT,
    THEATRES_ALERT,
    Poller,
    decide,
    evaluate,
    format_city_alert,
    format_open_alert,
    format_show_time,
    format_theatres_open_alert,
    format_times,
    in_quiet_hours,
)
from moviebot.providers.base import Provider, ProviderError

IST = timezone(timedelta(hours=5, minutes=30))
CITY = City(code="BANG", name="Bengaluru", slug="bengaluru")
MOVIE = Movie(id="ET001", title="Dune: Part Three", url="https://example.test/dune")
OTHER = Movie(id="ET002", title="Tom & Jerry <3")
ORION = Theatre(code="PVOO", name="PVR: Orion Mall, Dr Rajkumar Road")
FORUM = Theatre(code="INFM", name="INOX: Forum Mall")
SWAGATH = Theatre(code="SWGT", name="Swagath Garuda")
MIRAJ = Theatre(code="SRMJ", name="Miraj Cinemas: SRK Mall")
BROADWAY = Theatre(code="BWCB", name="Broadway Cinemas: Coimbatore")
THEATRES = {t.code: t for t in (ORION, FORUM, SWAGATH, MIRAJ, BROADWAY)}

NOW = datetime(2026, 12, 16, 18, 8, tzinfo=IST)  # a Wednesday
TODAY_1850 = "2026-12-16T18:50:00+05:30"
TODAY_1910 = "2026-12-16T19:10:00+05:30"
TOMORROW_1850 = "2026-12-17T18:50:00+05:30"


def at(hh: int, mm: int, ss: int = 0, day: int = 16) -> datetime:
    return datetime(2026, 12, day, hh, mm, ss, tzinfo=IST)


def show(start: str, *, available: bool = True, bands: tuple[tuple[int, int], ...] = (),
         closes: str | None = None, url: str | None = None, screen: str | None = None,
         availability: str | None = None) -> Show:
    return Show(start=start, available=available,
                price_bands=tuple(PriceBand(lo, hi) for lo, hi in bands),
                booking_closes=closes, url=url, screen=screen, availability=availability)


def fav(theatre: Theatre, max_price: int | None = None, before: int | None = None,
        prices: dict[str, int | None] | None = None,
        formats: tuple[str, ...] = ()) -> FavouriteTheatre:
    """`prices`: per-movie budgets at this theatre (movie id -> price, None = any price)."""
    return FavouriteTheatre(theatre, max_price=max_price, before_show_minutes=before,
                            movie_prices=tuple((prices or {}).items()), formats=formats)


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeStore:
    """Only the methods the poller uses, with the real Store's signatures."""

    def __init__(self) -> None:
        self.watches: dict[int, Watch] = {}
        self.extra_targets: list[Target] = []
        self.favourites: dict[tuple[int, str, str], list[FavouriteTheatre]] = {}
        self.city_marks: list[list[int]] = []
        self.sent: dict[int, set[tuple[str, str]]] = {}
        self.records: list[tuple[int, tuple[tuple[str, str], ...]]] = []
        self.quiet: dict[int, tuple[int, int]] = {}  # chat id -> quiet hours
        self._next = 1

    def get_quiet_hours(self, chat_id: int) -> tuple[int, int] | None:
        return self.quiet.get(chat_id)

    def set_favourites(self, chat_id: int, *theatres: Theatre | FavouriteTheatre,
                       provider: str = "fake", city: City = CITY) -> None:
        self.favourites[(chat_id, provider, city.code)] = [
            t if isinstance(t, FavouriteTheatre) else FavouriteTheatre(t) for t in theatres
        ]

    def list_favourites(self, chat_id: int, provider: str, city_code: str) -> list[FavouriteTheatre]:
        return list(self.favourites.get((chat_id, provider, city_code), []))

    def list_favourite_theatres(self, chat_id: int, provider: str, city_code: str) -> list[Theatre]:
        return [f.theatre for f in self.list_favourites(chat_id, provider, city_code)]

    def add(self, chat_id: int, movie: Movie, provider: str = "fake", city: City = CITY) -> Watch:
        w = Watch(
            id=self._next, chat_id=chat_id, provider=provider, city=city, movie=movie,
            created_at="2026-12-01T00:00:00Z",
        )
        self.watches[w.id] = w
        self._next += 1
        return w

    def get_watch(self, watch_id: int) -> Watch | None:
        return self.watches.get(watch_id)

    def pending_targets(self) -> list[Target]:
        groups: dict[tuple[str, str, str], list[Watch]] = {}
        for w in sorted(self.watches.values(), key=lambda w: w.id):
            if w.notified_at is None:
                groups.setdefault((w.provider, w.city.code, w.movie.id), []).append(w)
        targets = []
        for ws in groups.values():
            codes: list[str] = []
            for w in ws:
                for t in self.list_favourite_theatres(w.chat_id, w.provider, w.city.code):
                    if t.code not in codes:
                        codes.append(t.code)
            targets.append(
                Target(provider=ws[0].provider, city=ws[0].city, movie=ws[0].movie,
                       watch_ids=tuple(w.id for w in ws), theatres=tuple(codes))
            )
        return targets + self.extra_targets

    def mark_notified(self, watch_ids: list[int], when: str | None = None) -> None:
        when = when or datetime.now(UTC).isoformat()
        for wid in watch_ids:
            self.watches[wid] = replace(self.watches[wid], notified_at=when)

    def mark_city_notified(self, watch_ids: list[int], when: str | None = None) -> None:
        when = when or datetime.now(UTC).isoformat()
        self.city_marks.append(list(watch_ids))
        for wid in watch_ids:
            self.watches[wid] = replace(self.watches[wid], city_notified_at=when)

    def sent_theatre_alerts(self, watch_ids) -> dict[int, set[tuple[str, str]]]:
        return {wid: set(self.sent[wid]) for wid in watch_ids if self.sent.get(wid)}

    def record_theatre_alerts(self, watch_id: int, keys, when: str | None = None) -> None:
        keys = tuple(keys)
        if keys:
            self.sent.setdefault(watch_id, set()).update(keys)
            self.records.append((watch_id, keys))


class FakeProvider(Provider):
    name = "fake"
    display_name = "FakeShow"

    def __init__(self) -> None:
        self.open: set[str] = set()
        self.fail: Exception | None = None
        self.calls: list[str] = []
        self.theatre_calls: list[tuple[str, ...]] = []
        self.kwargs: list[dict] = []
        self.shows: dict[str, list[Show]] = {}  # theatre code -> shows, for every movie
        self.movie_shows: dict[str, dict[str, list[Show]]] = {}  # movie id -> overrides

    def open_at(self, theatre: Theatre, *dates: str) -> None:
        self.shows[theatre.code] = [show(f"{d}T18:50:00+05:30") for d in dates or ("2026-12-17",)]

    def set_shows(self, theatre: Theatre, *shows: Show, movie: Movie | None = None) -> None:
        if movie is None:
            self.shows[theatre.code] = list(shows)
        else:
            self.movie_shows.setdefault(movie.id, {})[theatre.code] = list(shows)

    async def find_city(self, query: str) -> list[City]:
        return [CITY]

    async def search_movies(self, query: str, city: City) -> list[Movie]:
        return [MOVIE]

    async def check_booking(self, movie: Movie, city: City, theatres=(), all_dates=False,
                            dates=()) -> BookingStatus:
        self.calls.append(movie.id)
        self.theatre_calls.append(tuple(theatres))
        self.kwargs.append({"theatres": tuple(theatres), "all_dates": all_dates, "dates": tuple(dates)})
        if self.fail:
            raise self.fail
        if movie.id not in self.open:
            return BookingStatus(open=False)
        shows = {**self.shows, **self.movie_shows.get(movie.id, {})}
        # Like the real contract: requested theatres with shows are always listed.
        venues = tuple(
            VenueShows(THEATRES.get(code, Theatre(code, code)),
                       tuple(sorted({s.start[:10] for s in ss})), tuple(ss))
            for code, ss in shows.items() if code in theatres and ss
        )
        return BookingStatus(open=True, url=f"https://example.test/book/{movie.id}",
                             show_dates=("2026-12-18", "2026-12-19"), venues=venues)


class Recorder:
    def __init__(self, fail_for: set[int] | None = None) -> None:
        self.sent: list[tuple[int, str, str | None]] = []
        self.admin: list[str] = []
        self.fail_for = fail_for or set()

    async def notify(self, chat_id: int, text: str, url: str | None) -> None:
        await asyncio.sleep(0)  # yield, like a real send, so races can show up
        if chat_id in self.fail_for:
            raise RuntimeError("telegram said no")
        self.sent.append((chat_id, text, url))

    async def admin_alert(self, text: str) -> None:
        self.admin.append(text)


def make_poller(store, provider, rec, clock: Clock | None = None, **kw) -> Poller:
    return Poller(store, {"fake": provider}, rec.notify, rec.admin_alert, delay_range=(0, 0),
                  clock=clock or Clock(), **kw)


@pytest.fixture
def env():
    store, provider, rec = FakeStore(), FakeProvider(), Recorder()
    poller = make_poller(store, provider, rec)
    return store, provider, rec, poller


async def test_open_notifies_and_marks(env):
    store, provider, rec, poller = env
    a, b = store.add(1, MOVIE), store.add(2, MOVIE)
    provider.open.add(MOVIE.id)

    summary = await poller.run_once()

    assert (summary.checked, summary.opened, summary.errors, summary.notified) == (1, 1, 0, 2)
    assert {chat for chat, _, _ in rec.sent} == {1, 2}
    chat, text, url = rec.sent[0]
    assert "<b>Dune: Part Three</b>" in text and "Bengaluru" in text and "FakeShow" in text
    assert "Fri 18 Dec" in text
    assert url == "https://example.test/book/ET001"
    assert store.watches[a.id].notified_at and store.watches[b.id].notified_at

    # already notified: nothing pending, nothing re-sent
    rec.sent.clear()
    summary = await poller.run_once()
    assert summary.checked == 0 and rec.sent == []


async def test_closed_does_nothing(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)

    summary = await poller.run_once()

    assert (summary.checked, summary.opened, summary.errors) == (1, 0, 0)
    assert rec.sent == [] and rec.admin == []
    assert store.watches[w.id].notified_at is None


async def test_errors_alert_once_after_three_cycles_then_recover(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    provider.fail = ProviderError("blocked by WAF")

    for cycle in range(1, 6):
        summary = await poller.run_once()
        assert summary.errors == 1
        assert len(rec.admin) == (0 if cycle < 3 else 1)
    assert "FakeShow" in rec.admin[0] and "blocked by WAF" in rec.admin[0]
    assert store.watches[w.id].notified_at is None
    assert rec.sent == []

    provider.fail = None
    await poller.run_once()
    assert len(rec.admin) == 2 and "working again" in rec.admin[1]

    await poller.run_once()  # still healthy: no more alerts
    assert len(rec.admin) == 2


async def test_failure_streak_resets_on_success(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    for fail in (True, True, False, True, True):
        provider.fail = ProviderError("x") if fail else None
        await poller.run_once()
    assert rec.admin == []


async def test_unexpected_exception_counts_as_error(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    provider.fail = ValueError("parse bug")
    summary = await poller.run_once()
    assert summary.errors == 1
    assert store.watches[w.id].notified_at is None


async def test_one_failed_send_does_not_block_others(env):
    store, provider, _, _ = env
    rec = Recorder(fail_for={2})
    poller = make_poller(store, provider, rec)
    a, b, c = store.add(1, MOVIE), store.add(2, MOVIE), store.add(3, MOVIE)
    provider.open.add(MOVIE.id)

    summary = await poller.run_once()

    assert [chat for chat, _, _ in rec.sent] == [1, 3]
    assert summary.notified == 2
    assert store.watches[a.id].notified_at and store.watches[c.id].notified_at
    assert store.watches[b.id].notified_at is None  # retried next cycle


async def test_unknown_provider_skipped(env):
    store, provider, rec, poller = env
    stray = store.add(9, OTHER, provider="district")
    store.add(1, MOVIE)
    provider.open.add(MOVIE.id)

    summary = await poller.run_once()

    assert summary.skipped == 1 and summary.checked == 1
    assert provider.calls == [MOVIE.id]
    assert store.watches[stray.id].notified_at is None
    assert [chat for chat, _, _ in rec.sent] == [1]


async def test_one_target_crash_does_not_stop_cycle(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.add(2, OTHER)
    provider.open.update({MOVIE.id, OTHER.id})
    # a target referencing a watch id the store can't load must not break the loop
    store.extra_targets.append(Target(provider="fake", city=CITY, movie=MOVIE, watch_ids=(999,)))

    def boom(watch_id: int):
        if watch_id == 1:
            raise RuntimeError("db hiccup")
        return FakeStore.get_watch(store, watch_id)

    store.get_watch = boom  # type: ignore[method-assign]
    await poller.run_once()
    assert [chat for chat, _, _ in rec.sent] == [2]


async def test_overlapping_runs_are_skipped():
    store, rec = FakeStore(), Recorder()
    gate = asyncio.Event()

    class SlowProvider(FakeProvider):
        async def check_booking(self, movie, city, theatres=(), all_dates=False, dates=()):
            await gate.wait()
            return BookingStatus(open=False)

    store.add(1, MOVIE)
    poller = make_poller(store, SlowProvider(), rec)
    first = asyncio.create_task(poller.run_once())
    await asyncio.sleep(0)
    second = await poller.run_once()
    assert second.overlapped
    gate.set()
    assert (await first).checked == 1


async def test_polite_delay_between_calls():
    store, provider, rec = FakeStore(), FakeProvider(), Recorder()
    pauses: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        pauses.append(seconds)

    store.add(1, MOVIE)
    store.add(1, OTHER)
    poller = Poller(store, {"fake": provider}, rec.notify, rec.admin_alert,
                    delay_range=(1, 3), sleep=fake_sleep, clock=Clock())
    await poller.run_once()
    assert len(pauses) == 1 and 1 <= pauses[0] <= 3


def test_alert_escapes_html():
    city = City(code="X", name="A&B <City>", slug="x")
    text = format_open_alert(OTHER, city, "FakeShow", BookingStatus(open=True))
    assert "<b>Tom &amp; Jerry &lt;3</b>" in text
    assert "A&amp;B &lt;City&gt;" in text
    assert "Shows on" not in text


def test_default_constructor_fields():
    store, provider, rec = FakeStore(), FakeProvider(), Recorder()
    poller = Poller(store, {"fake": provider}, rec.notify, rec.admin_alert)
    assert poller.window_interval == 180.0
    now = poller.clock()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)


# --- legacy decide() (still imported by bot.py) ------------------------------------------------

OPEN = BookingStatus(
    open=True,
    venues=(VenueShows(ORION, ("2026-12-17", "2026-12-18")), VenueShows(SWAGATH, ("2026-12-19",))),
)


def test_decide_not_open():
    closed = BookingStatus(open=False, venues=OPEN.venues)
    assert decide(closed, [], False) == (None, [])
    assert decide(closed, [ORION], False) == (None, [])
    assert decide(closed, [ORION], True) == (None, [])


def test_decide_no_favourites_is_final():
    assert decide(OPEN, [], False) == (FINAL, [])
    assert decide(OPEN, [], True) == (FINAL, [])  # e.g. favourites were removed after the city alert


def test_decide_favourite_open_is_final_in_favourites_order():
    kind, venues = decide(OPEN, [SWAGATH, FORUM, ORION], False)
    assert kind == FINAL
    assert [v.theatre.code for v in venues] == ["SWGT", "PVOO"]
    assert decide(OPEN, [ORION], True)[0] == FINAL  # after a city alert


def test_decide_favourites_not_open_city_alert_once():
    assert decide(OPEN, [FORUM], False) == (CITY_ALERT, [])
    assert decide(OPEN, [FORUM], True) == (None, [])
    assert decide(BookingStatus(open=True), [FORUM], False) == (CITY_ALERT, [])


def test_decide_matches_by_code_not_name():
    renamed = Theatre(code="PVOO", name="PVR Orion (new name)")
    kind, venues = decide(OPEN, [renamed], False)
    assert kind == FINAL and venues[0].theatre == ORION


def test_decide_accepts_favourite_rules():
    assert decide(OPEN, [fav(ORION, 200, 45)], False)[0] == FINAL


# --- favourite theatres through the cycle ---------------------------------------------------


async def test_check_booking_receives_target_theatres(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.add(2, MOVIE)
    store.set_favourites(1, ORION, FORUM)
    store.set_favourites(2, FORUM, SWAGATH)
    await poller.run_once()
    assert provider.theatre_calls == [("PVOO", "INFM", "SWGT")]


async def test_mixed_users_on_one_target(env):
    store, provider, rec, poller = env
    plain = store.add(1, MOVIE)  # no favourites
    lucky = store.add(2, MOVIE)  # one favourite is open, one isn't
    waiting = store.add(3, MOVIE)  # favourite not open yet
    store.set_favourites(2, FORUM, ORION)
    store.set_favourites(3, FORUM)
    provider.open.add(MOVIE.id)
    provider.open_at(ORION, "2026-12-17", "2026-12-18")

    summary = await poller.run_once()

    sent = {chat: (text, url) for chat, text, url in rec.sent}
    assert set(sent) == {1, 2, 3}
    assert "in Bengaluru on FakeShow" in sent[1][0] and "your theatres" not in sent[1][0]
    assert "at your theatres in Bengaluru on FakeShow:" in sent[2][0]
    assert (
        "• PVR: Orion Mall, Dr Rajkumar Road\n   Thu 17 Dec: 6:50 PM\n   Fri 18 Dec: 6:50 PM"
        in sent[2][0]
    )
    assert "INOX" not in sent[2][0]
    assert "but not yet at your theatres" in sent[3][0] and "Not yet at: INOX: Forum Mall" in sent[3][0]
    assert all(url == "https://example.test/book/ET001" for _, url in sent.values())

    assert store.watches[plain.id].notified_at
    # FORUM hasn't opened yet, so the watch keeps going for it.
    assert store.watches[lucky.id].notified_at is None
    assert store.sent[lucky.id] == {("PVOO", "open")}
    assert store.watches[waiting.id].notified_at is None
    assert store.watches[waiting.id].city_notified_at
    assert (summary.notified, summary.city_alerts, summary.theatre_alerts) == (1, 1, 1)

    # FORUM opens: only FORUM is announced, and now the watch is done.
    rec.sent.clear()
    provider.open_at(FORUM, "2026-12-20")
    await poller.run_once()
    sent = {chat: text for chat, text, _ in rec.sent}
    assert "• INOX: Forum Mall\n   Sun 20 Dec: 6:50 PM" in sent[2] and "PVR" not in sent[2]
    assert store.watches[lucky.id].notified_at and store.watches[waiting.id].notified_at


async def test_city_alert_not_repeated(env):
    store, provider, rec, poller = env
    w = store.add(3, MOVIE)
    store.set_favourites(3, FORUM)
    provider.open.add(MOVIE.id)

    for _ in range(3):
        await poller.run_once()

    assert len(rec.sent) == 1 and "not yet at your theatres" in rec.sent[0][1]
    assert store.city_marks == [[w.id]]
    assert store.watches[w.id].notified_at is None
    assert provider.calls == [MOVIE.id] * 3  # still being watched


async def test_city_alert_then_final_later(env):
    store, provider, rec, poller = env
    w = store.add(3, MOVIE)
    store.set_favourites(3, FORUM)
    provider.open.add(MOVIE.id)
    await poller.run_once()

    provider.open_at(FORUM, "2026-12-20")
    await poller.run_once()

    assert len(rec.sent) == 2
    assert "not yet at your theatres" in rec.sent[0][1]
    assert "at your theatres in Bengaluru" in rec.sent[1][1]
    assert "• INOX: Forum Mall\n   Sun 20 Dec: 6:50 PM" in rec.sent[1][1]
    assert store.watches[w.id].notified_at

    rec.sent.clear()
    await poller.run_once()
    assert rec.sent == []


async def test_removing_favourites_turns_waiting_watch_final(env):
    store, provider, rec, poller = env
    w = store.add(3, MOVIE)
    store.set_favourites(3, FORUM)
    provider.open.add(MOVIE.id)
    await poller.run_once()

    store.set_favourites(3)  # removed them all: back to "anywhere in the city"
    await poller.run_once()

    assert len(rec.sent) == 2 and "in Bengaluru on FakeShow" in rec.sent[1][1]
    assert store.watches[w.id].notified_at


async def test_city_alert_skipped_when_favourite_not_requested(env):
    store, provider, rec, poller = env
    w = store.add(3, MOVIE)
    store.set_favourites(3, ORION)
    provider.open.add(MOVIE.id)
    provider.open_at(FORUM)
    real = store.pending_targets

    def stale_targets():
        targets = real()  # theatres=("PVOO",)
        store.set_favourites(3, ORION, FORUM)  # FORUM added after targets loaded
        return targets

    store.pending_targets = stale_targets  # type: ignore[method-assign]
    await poller.run_once()
    # FORUM wasn't asked about, so "not open at your theatres" isn't known yet: send nothing.
    assert rec.sent == [] and store.watches[w.id].city_notified_at is None

    store.pending_targets = real  # type: ignore[method-assign]
    await poller.run_once()
    assert len(rec.sent) == 1 and "• INOX: Forum Mall" in rec.sent[0][1]
    assert store.sent[w.id] == {("INFM", "open")}
    assert store.watches[w.id].notified_at is None  # ORION hasn't opened yet


async def test_failed_send_means_no_mark_for_either_alert(env):
    store, provider, _, _ = env
    rec = Recorder(fail_for={2, 3})
    poller = make_poller(store, provider, rec)
    ok = store.add(1, MOVIE)
    final = store.add(2, MOVIE)
    city = store.add(3, MOVIE)
    store.set_favourites(2, ORION)
    store.set_favourites(3, FORUM)
    provider.open.add(MOVIE.id)
    provider.open_at(ORION)

    summary = await poller.run_once()

    assert [chat for chat, _, _ in rec.sent] == [1]
    assert store.watches[ok.id].notified_at
    assert store.watches[final.id].notified_at is None
    assert store.sent == {}
    assert store.watches[city.id].city_notified_at is None
    assert store.city_marks == []
    assert (summary.notified, summary.city_alerts) == (1, 0)

    rec.fail_for.clear()
    await poller.run_once()  # retried next cycle
    assert {chat for chat, _, _ in rec.sent} == {1, 2, 3}
    assert store.watches[final.id].notified_at and store.watches[city.id].city_notified_at


async def test_favourites_lookup_failure_skips_only_that_watch(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    bad = store.add(2, MOVIE)
    store.add(3, MOVIE)
    provider.open.add(MOVIE.id)
    targets = store.pending_targets()  # built before the lookup starts failing
    store.pending_targets = lambda: targets  # type: ignore[method-assign]
    real = store.list_favourites

    def flaky(chat_id: int, provider_name: str, city_code: str):
        if chat_id == 2:
            raise RuntimeError("db hiccup")
        return real(chat_id, provider_name, city_code)

    store.list_favourites = flaky  # type: ignore[method-assign]
    await poller.run_once()

    assert [chat for chat, _, _ in rec.sent] == [1, 3]
    assert store.watches[bad.id].notified_at is None


def test_theatre_alerts_escape_and_cap():
    city = City(code="X", name="A&B", slug="x")
    venues = [VenueShows(Theatre("Q", "Q<1> & Co"), tuple(f"2026-12-{d:02d}" for d in range(1, 10)))]
    text = format_theatres_open_alert(OTHER, city, "Fake&Show", venues)
    assert "<b>Tom &amp; Jerry &lt;3</b> at your theatres in A&amp;B on Fake&amp;Show:" in text
    assert "• Q&lt;1&gt; &amp; Co: Tue 1 Dec" in text and "+3 more" in text

    many = [Theatre(str(i), f"T<{i}> " + "x" * 60) for i in range(5)]
    alert = format_city_alert(OTHER, city, many)
    assert alert.startswith("Bookings opened for <b>Tom &amp; Jerry &lt;3</b> in A&amp;B, but not yet")
    not_yet = alert.split("\nNot yet at: ")[1]
    assert not_yet.count("T&lt;") == 3 and not_yet.endswith("+2 more") and "…" in not_yet
    assert len(not_yet) < 200


# --- evaluate(): the per-watch rules ----------------------------------------------------------


def status_with(*venues: tuple[Theatre, tuple[Show, ...]], open: bool = True) -> BookingStatus:
    return BookingStatus(
        open=open, url="https://example.test/book",
        show_dates=("2026-12-16",),
        venues=tuple(VenueShows(t, tuple(sorted({s.start[:10] for s in ss})), ss) for t, ss in venues),
    )


def ev(status, favourites, sent=(), city_notified=False, checked=None, now=NOW, movie=MOVIE, **kw):
    if checked is None:
        checked = [f.theatre.code for f in favourites]
    return evaluate(status, favourites, set(sent), city_notified, checked, now,
                    movie=movie, city=CITY, provider_display="FakeShow", **kw)


def kinds(plan) -> list[str]:
    return [m.kind for m in plan.messages]


def test_evaluate_not_open():
    st = status_with((MIRAJ, (show(TODAY_1850),)), open=False)
    plan = ev(st, [fav(MIRAJ, before=45)])
    assert plan.state == "not_open" and plan.messages == () and not plan.mark_notified
    assert ev(st, []).messages == ()


def test_evaluate_no_favourites_final():
    plan = ev(status_with(), [])
    assert kinds(plan) == [FINAL]
    msg = plan.messages[0]
    assert msg.mark_notified and "in Bengaluru on FakeShow" in msg.text
    assert msg.url == "https://example.test/book"
    assert plan.state == "open_city"


def test_evaluate_open_rule_one_message_with_dates_and_limit():
    st = status_with(
        (BROADWAY, (show(TOMORROW_1850), show("2026-12-18T10:00:00+05:30"))),
        (ORION, (show(TOMORROW_1850),)),
    )
    plan = ev(st, [fav(BROADWAY, 200), fav(ORION)])
    assert kinds(plan) == [THEATRES_ALERT]
    msg = plan.messages[0]
    assert (
        "• Broadway Cinemas: Coimbatore · tickets up to ₹200\n"
        "   Thu 17 Dec: 6:50 PM\n   Fri 18 Dec: 10:00 AM"
    ) in msg.text
    # the favourite with no price limit gets no "tickets up to" suffix
    assert msg.text.endswith("• PVR: Orion Mall, Dr Rajkumar Road\n   Thu 17 Dec: 6:50 PM")
    assert set(msg.record) == {("BWCB", "open"), ("PVOO", "open")}
    assert msg.mark_notified  # every open-rule favourite announced, no per-show ones
    assert plan.state == "open_theatres"


def test_evaluate_open_rule_only_matching_dates_listed():
    st = status_with((BROADWAY, (
        show(TOMORROW_1850, bands=((201, 300),)),
        show("2026-12-18T10:00:00+05:30", bands=((101, 200),)),
    )),)
    msg = ev(st, [fav(BROADWAY, 200)]).messages[0]
    assert (
        "• Broadway Cinemas: Coimbatore · tickets up to ₹200\n   Fri 18 Dec: 10:00 AM" in msg.text
    )


def test_evaluate_open_rule_partial_keeps_watch_and_skips_city_alert():
    st = status_with((BROADWAY, (show(TOMORROW_1850),)))
    plan = ev(st, [fav(BROADWAY), fav(FORUM)])
    assert kinds(plan) == [THEATRES_ALERT]
    assert "INOX" not in plan.messages[0].text
    assert not plan.messages[0].mark_notified and not plan.mark_notified


def test_evaluate_open_key_already_sent():
    st = status_with((BROADWAY, (show(TOMORROW_1850),)))
    plan = ev(st, [fav(BROADWAY)], sent={("BWCB", "open")})
    assert plan.messages == () and plan.mark_notified  # nothing left to wait for
    assert plan.state == "open_theatres"

    plan = ev(st, [fav(BROADWAY), fav(FORUM)], sent={("BWCB", "open")})
    assert plan.messages == () and not plan.mark_notified


def test_evaluate_open_rule_past_shows_only():
    st = status_with((BROADWAY, (show("2026-12-16T10:00:00+05:30"),)))
    plan = ev(st, [fav(BROADWAY)])
    # Nothing to announce, but the theatre does have a matching show: no city alert.
    assert plan.messages == () and not plan.mark_notified


@pytest.mark.parametrize(
    ("kwargs", "matches"),
    [
        ({"bands": ((201, 300),)}, False),  # band above the limit
        ({"bands": ((101, 200),)}, True),
        ({"bands": ((0, 100), (201, 300))}, True),  # any band within
        ({"bands": ((150, 250),)}, True),  # low end counts
        ({}, True),  # no band info: match
        ({"available": False}, False),  # sold out
    ],
)
def test_evaluate_price_limits(kwargs, matches):
    st = status_with((BROADWAY, (show(TOMORROW_1850, **kwargs),)))
    plan = ev(st, [fav(BROADWAY, 200)])
    assert kinds(plan) == ([THEATRES_ALERT] if matches else [CITY_ALERT])


def test_evaluate_no_limit_ignores_bands():
    st = status_with((BROADWAY, (show(TOMORROW_1850, bands=((901, 1000),)),)))
    assert kinds(ev(st, [fav(BROADWAY)])) == [THEATRES_ALERT]


def test_evaluate_per_show_example_message():
    st = status_with((MIRAJ, (show(TODAY_1850, url="https://example.test/show/1"),)))
    plan = ev(st, [fav(MIRAJ, 200, 45)])
    assert kinds(plan) == [SHOW_ALERT]
    msg = plan.messages[0]
    assert msg.text == (
        "⏰ Tickets up to ₹200 are available for <b>Dune: Part Three</b> at "
        "Miraj Cinemas: SRK Mall: today 6:50 PM (starts in 42 min)"
    )
    assert msg.url == "https://example.test/show/1"
    assert msg.record == (("SRMJ", TODAY_1850),)
    assert not msg.mark_notified and not plan.mark_notified
    assert plan.state == "waiting_show"


def test_evaluate_per_show_falls_back_to_booking_url():
    st = status_with((MIRAJ, (show(TODAY_1850),)))
    assert ev(st, [fav(MIRAJ, before=45)]).messages[0].url == "https://example.test/book"


@pytest.mark.parametrize(
    ("now", "closes", "due"),
    [
        (at(18, 4, 59), None, False),  # before the window
        (at(18, 5), None, True),  # window opens exactly N before
        (at(18, 30), None, True),
        (at(18, 49, 59), None, True),  # no booking_closes: until start
        (at(18, 50), None, False),
        (at(18, 39), "2026-12-16T18:40:00+05:30", True),
        (at(18, 40), "2026-12-16T18:40:00+05:30", False),  # after booking closes
    ],
)
def test_evaluate_per_show_window_boundaries(now, closes, due):
    st = status_with((MIRAJ, (show(TODAY_1850, closes=closes),)))
    plan = ev(st, [fav(MIRAJ, before=45)], now=now)
    assert kinds(plan) == ([SHOW_ALERT] if due else [])


def test_evaluate_per_show_window_uses_utc_now_against_offset_starts():
    st = status_with((MIRAJ, (show(TODAY_1850),)))
    now_utc = datetime(2026, 12, 16, 12, 40, tzinfo=UTC)  # 18:10 IST
    assert kinds(ev(st, [fav(MIRAJ, before=45)], now=now_utc)) == [SHOW_ALERT]


def test_evaluate_per_show_not_repeated():
    st = status_with((MIRAJ, (show(TODAY_1850),)))
    plan = ev(st, [fav(MIRAJ, before=45)], sent={("SRMJ", TODAY_1850)})
    assert plan.messages == () and not plan.mark_notified


def test_evaluate_per_show_price_and_sold_out():
    st = status_with((MIRAJ, (
        show(TODAY_1850, bands=((201, 300),)),
        show(TODAY_1910, available=False),
    )))
    # Neither show matches: no per-show alert, and the theatre counts as "not open" yet.
    assert kinds(ev(st, [fav(MIRAJ, 200, 45)])) == [CITY_ALERT]
    assert ev(st, [fav(MIRAJ, 200, 45)], city_notified=True).messages == ()


def test_evaluate_per_show_groups_due_shows():
    st = status_with((MIRAJ, (
        show(TODAY_1910, url="https://example.test/show/2"),
        show(TODAY_1850, url="https://example.test/show/1"),
        show(TOMORROW_1850),  # not due
    )))
    plan = ev(st, [fav(MIRAJ, before=90)])
    assert kinds(plan) == [SHOW_ALERT]
    msg = plan.messages[0]
    assert msg.text.splitlines() == [
        "⏰ Tickets are available for <b>Dune: Part Three</b> at Miraj Cinemas: SRK Mall:",
        "• today 6:50 PM (starts in 42 min)",
        "• today 7:10 PM (starts in 1 h 2 min)",
    ]
    assert msg.record == (("SRMJ", TODAY_1850), ("SRMJ", TODAY_1910))
    assert msg.url == "https://example.test/show/1"

    # One already sent: only the other one goes out.
    plan = ev(st, [fav(MIRAJ, before=90)], sent={("SRMJ", TODAY_1850)})
    assert plan.messages[0].record == (("SRMJ", TODAY_1910),)
    assert "today 7:10 PM" in plan.messages[0].text and "6:50" not in plan.messages[0].text


def test_evaluate_per_show_separate_messages_per_theatre():
    st = status_with((MIRAJ, (show(TODAY_1850),)), (ORION, (show(TODAY_1850),)))
    plan = ev(st, [fav(MIRAJ, before=45), fav(ORION, before=60)])
    assert kinds(plan) == [SHOW_ALERT, SHOW_ALERT]


def test_evaluate_per_show_watch_never_ends():
    st = status_with((MIRAJ, (show(TODAY_1850),)), (BROADWAY, (show(TOMORROW_1850),)))
    favs = [fav(MIRAJ, before=45), fav(BROADWAY)]
    plan = ev(st, favs, sent={("SRMJ", TODAY_1850), ("BWCB", "open")})
    assert plan.messages == () and not plan.mark_notified


def test_evaluate_city_alert_not_sent_for_per_show_matches_outside_window():
    st = status_with((MIRAJ, (show(TOMORROW_1850),)))
    plan = ev(st, [fav(MIRAJ, 200, 45)])
    assert plan.messages == () and plan.state == "waiting_show"


def test_evaluate_city_alert_once():
    st = status_with((MIRAJ, (show(TODAY_1850, bands=((301, 400),)),)))
    favs = [fav(MIRAJ, 200, 45), fav(BROADWAY, 200)]
    plan = ev(st, favs)
    assert kinds(plan) == [CITY_ALERT]
    msg = plan.messages[0]
    assert msg.mark_city_notified and not msg.mark_notified
    assert "Not yet at: Miraj Cinemas: SRK Mall, Broadway Cinemas: Coimbatore" in msg.text
    assert plan.state == "open_city"

    assert ev(st, favs, city_notified=True).messages == ()
    # An "open" alert went out before (e.g. those shows are gone now): no city alert.
    assert ev(st, favs, sent={("BWCB", "open")}).messages == ()


def test_evaluate_mid_cycle_guard():
    # BROADWAY was added after the check was planned, so it wasn't asked about.
    st = status_with()
    favs = [fav(MIRAJ), fav(BROADWAY)]
    assert ev(st, favs, checked={"SRMJ"}).messages == ()  # no city alert because of it
    assert kinds(ev(st, favs)) == [CITY_ALERT]

    st = status_with((MIRAJ, (show(TOMORROW_1850),)), (BROADWAY, (show(TOMORROW_1850),)))
    plan = ev(st, favs, checked={"SRMJ"})
    assert kinds(plan) == [THEATRES_ALERT]
    assert "Broadway" not in plan.messages[0].text
    assert plan.messages[0].record == (("SRMJ", "open"),)
    assert not plan.messages[0].mark_notified  # the watch doesn't end because of it

    plan = ev(st, favs, sent={("SRMJ", "open")}, checked={"SRMJ"})
    assert plan.messages == () and not plan.mark_notified


def test_evaluate_coimbatore_example():
    st = status_with(
        (MIRAJ, (show(TODAY_1850, bands=((101, 200),)), show(TOMORROW_1850))),
        (BROADWAY, (show(TOMORROW_1850, bands=((101, 200), (201, 300))),)),
    )
    favs = [fav(MIRAJ, 200, 45), fav(BROADWAY, 200)]
    plan = ev(st, favs)
    assert kinds(plan) == [THEATRES_ALERT, SHOW_ALERT]
    assert (
        "• Broadway Cinemas: Coimbatore · tickets up to ₹200\n   Thu 17 Dec: 6:50 PM"
        in plan.messages[0].text
    )
    assert "Miraj" not in plan.messages[0].text
    assert "Miraj Cinemas: SRK Mall: today 6:50 PM" in plan.messages[1].text
    assert not any(m.mark_notified for m in plan.messages) and not plan.mark_notified
    assert plan.state == "open_theatres"


def test_evaluate_shows_only():
    st = status_with((MIRAJ, (show(TODAY_1850),)), (BROADWAY, (show(TOMORROW_1850),)))
    plan = ev(st, [fav(MIRAJ, before=45), fav(BROADWAY)], shows_only=True)
    assert kinds(plan) == [SHOW_ALERT] and not plan.mark_notified
    assert ev(status_with(), [], shows_only=True).messages == ()


def test_evaluate_escapes_html():
    odd = Theatre("ODD", "A&B <Cinema>")
    st = status_with((odd, (show(TODAY_1850),)))
    text = ev(st, [fav(odd, before=45)], movie=OTHER).messages[0].text
    assert "<b>Tom &amp; Jerry &lt;3</b> at A&amp;B &lt;Cinema&gt;" in text
    st = status_with((odd, (show(TOMORROW_1850),)))
    text = ev(st, [fav(odd)], movie=OTHER).messages[0].text
    assert "<b>Tom &amp; Jerry &lt;3</b>" in text and "• A&amp;B &lt;Cinema&gt;" in text


def test_format_show_time():
    assert format_show_time(datetime.fromisoformat(TODAY_1850), NOW) == "today 6:50 PM"
    assert format_show_time(datetime.fromisoformat("2026-12-17T00:15:00+05:30"), NOW) == "tomorrow 12:15 AM"
    assert format_show_time(datetime.fromisoformat("2026-12-18T12:05:00+05:30"), NOW) == "Fri 18 Dec 12:05 PM"
    # "today" is the show's own date: 19:00 UTC on the 16th is already the 17th in IST.
    late = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
    assert format_show_time(datetime.fromisoformat(TOMORROW_1850), late) == "today 6:50 PM"


# --- main cycle with rules ------------------------------------------------------------------


async def test_all_dates_only_when_needed(env):
    store, provider, rec, poller = env
    provider.open.add(MOVIE.id)
    w = store.add(1, MOVIE)

    await poller.run_once()  # no favourites
    assert provider.kwargs[-1]["all_dates"] is False

    store.watches[w.id] = replace(store.watches[w.id], notified_at=None)
    store.set_favourites(1, fav(ORION), fav(MIRAJ, 200, 45))  # no limit / per-show with limit
    await poller.run_once()
    assert provider.kwargs[-1]["all_dates"] is False

    store.set_favourites(1, fav(ORION), fav(FORUM, 200))  # open-rule with limit, not sent
    await poller.run_once()
    assert provider.kwargs[-1]["all_dates"] is True

    store.sent[w.id] = {("INFM", "open")}  # its alert went out
    await poller.run_once()
    assert provider.kwargs[-1]["all_dates"] is False


async def test_all_dates_for_one_user_of_many(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.add(2, MOVIE)
    store.set_favourites(2, fav(BROADWAY, 150))
    await poller.run_once()
    assert provider.kwargs == [{"theatres": ("BWCB",), "all_dates": True, "dates": ()}]


async def test_main_cycle_sends_due_show_once(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 200, 45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850, url="https://example.test/show/1"), show(TOMORROW_1850))

    summary = await poller.run_once()
    assert summary.show_alerts == 1 and len(rec.sent) == 1
    assert rec.sent[0][2] == "https://example.test/show/1"
    assert store.sent[w.id] == {("SRMJ", TODAY_1850)}
    assert store.watches[w.id].notified_at is None and store.watches[w.id].city_notified_at is None

    await poller.run_once()
    assert len(rec.sent) == 1


async def test_main_cycle_passes_lookahead_dates_near_midnight(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850))
    await poller.run_once()  # 18:08: no extra dates; this also learns the show offset
    assert provider.kwargs[-1]["dates"] == ()

    poller.clock.now = at(23, 30)
    await poller.run_once()
    assert provider.kwargs[-1]["dates"] == ("2026-12-16", "2026-12-17")


async def test_failed_show_alert_retried(env):
    store, provider, _, _ = env
    rec = Recorder(fail_for={1})
    poller = make_poller(store, provider, rec)
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850))

    await poller.run_once()
    assert store.sent == {}
    rec.fail_for.clear()
    await poller.run_once()
    assert len(rec.sent) == 1 and store.sent[w.id] == {("SRMJ", TODAY_1850)}


# --- window pass ----------------------------------------------------------------------------


async def test_window_pass_skips_without_cache(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850))

    summary = await poller.run_window_once()
    assert summary.checked == 0 and provider.calls == [] and rec.sent == []


async def test_window_pass_checks_only_near_window_targets(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)  # Miraj show today: near
    store.add(1, OTHER)  # Miraj shows only tomorrow: not near
    third = Movie(id="ET003", title="Open rule only")
    store.add(2, third)
    store.set_favourites(1, fav(MIRAJ, 200, 45), fav(BROADWAY))
    store.set_favourites(2, fav(BROADWAY))
    provider.open.update({MOVIE.id, OTHER.id, third.id})
    provider.set_shows(MIRAJ, show(TODAY_1850, available=False), show(TOMORROW_1850), movie=MOVIE)
    provider.set_shows(MIRAJ, show(TOMORROW_1850), movie=OTHER)
    provider.set_shows(BROADWAY, show(TOMORROW_1850), movie=third)

    poller.clock.now = at(17, 0)
    await poller.run_once()
    assert len(provider.calls) == 3
    provider.calls.clear()
    provider.kwargs.clear()
    rec.sent.clear()

    poller.clock.now = at(18, 1, 59)  # 18:05 is more than 180 s away
    assert (await poller.run_window_once()).checked == 0

    poller.clock.now = at(18, 2)  # window opens within the next pass
    summary = await poller.run_window_once()
    assert summary.checked == 1 and provider.calls == [MOVIE.id]
    assert provider.kwargs == [{"theatres": ("SRMJ",), "all_dates": False, "dates": ("2026-12-16",)}]
    assert rec.sent == []  # sold out so far (and not inside the window yet)

    provider.set_shows(MIRAJ, show(TODAY_1850), show(TOMORROW_1850), movie=MOVIE)  # released
    poller.clock.now = at(18, 8)
    summary = await poller.run_window_once()
    assert summary.show_alerts == 1 and len(rec.sent) == 1
    assert "today 6:50 PM (starts in 42 min)" in rec.sent[0][1]

    # Sent: nothing near is left, so no more requests.
    poller.clock.now = at(18, 11)
    assert (await poller.run_window_once()).checked == 0
    assert len(provider.calls) == 2


async def test_window_pass_dates_across_midnight(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=60))
    provider.open.add(MOVIE.id)
    late, early = "2026-12-16T23:58:00+05:30", "2026-12-17T00:01:00+05:30"
    provider.set_shows(MIRAJ, show(late), show(early))
    poller.clock.now = at(22, 0)
    await poller.run_once()

    poller.clock.now = at(22, 57)  # 23:58's window opens 22:58; 00:01's at 23:01, too far
    await poller.run_window_once()
    assert provider.kwargs[-1]["dates"] == ("2026-12-16",)
    assert rec.sent == []

    poller.clock.now = at(22, 59)  # both windows open before the next pass
    await poller.run_window_once()
    assert provider.kwargs[-1]["dates"] == ("2026-12-16", "2026-12-17")
    assert len(rec.sent) == 1 and "today 11:58 PM (starts in 59 min)" in rec.sent[0][1]

    poller.clock.now = at(23, 2)  # 23:58 was sent: only tomorrow's date is asked for
    await poller.run_window_once()
    assert provider.kwargs[-1]["dates"] == ("2026-12-17",)
    assert len(rec.sent) == 2 and "tomorrow 12:01 AM (starts in 59 min)" in rec.sent[1][1]


async def test_window_pass_skips_ended_and_over_limit_shows(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 200, 45))
    provider.open.add(MOVIE.id)
    provider.set_shows(
        MIRAJ,
        show("2026-12-16T18:20:00+05:30", closes="2026-12-16T18:05:00+05:30"),  # booking closed
        show(TODAY_1850, bands=((301, 400),)),  # over the limit
    )
    await poller.run_once()
    assert (await poller.run_window_once()).checked == 0


async def test_window_pass_overlap_guard():
    store, rec = FakeStore(), Recorder()
    gate = asyncio.Event()

    class SlowProvider(FakeProvider):
        slow = False

        async def check_booking(self, *args, **kwargs):
            if self.slow:
                await gate.wait()
            return await super().check_booking(*args, **kwargs)

    provider = SlowProvider()
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850, available=False))
    poller = make_poller(store, provider, rec)
    await poller.run_once()

    provider.slow = True
    first = asyncio.create_task(poller.run_window_once())
    await asyncio.sleep(0)
    assert (await poller.run_window_once()).overlapped
    # The main cycle has its own guard, so it isn't blocked by the window pass.
    main = asyncio.create_task(poller.run_once())
    await asyncio.sleep(0)
    assert not main.done()
    gate.set()
    assert (await first).checked == 1
    assert not (await main).overlapped


async def test_window_errors_share_admin_alerts(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850, available=False))
    poller.clock.now = at(17, 0)
    await poller.run_once()

    provider.fail = ProviderError("blocked")
    poller.clock.now = at(18, 3)
    assert (await poller.run_window_once()).errors == 1
    await poller.run_once()
    assert rec.admin == []
    await poller.run_window_once()
    assert len(rec.admin) == 1 and "blocked" in rec.admin[0]


# --- check_now ------------------------------------------------------------------------------


async def test_check_now_not_open_and_gone(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    result = await poller.check_now([w.id, 999])
    assert [(r.watch_id, r.state) for r in result] == [(w.id, "not_open"), (999, "gone")]
    assert result[0].line == "<b>Dune: Part Three</b>: not open yet"
    assert result[0].alerts_sent == 0


async def test_check_now_open_city_no_favourites(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    provider.open.add(MOVIE.id)
    [r] = await poller.check_now([w.id])
    assert (r.state, r.line, r.alerts_sent) == ("open_city", "<b>Dune: Part Three</b>: open in Bengaluru", 1)
    assert store.watches[w.id].notified_at
    await poller.run_once()
    assert len(rec.sent) == 1


async def test_check_now_open_city_not_at_theatres(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(BROADWAY, 200))
    provider.open.add(MOVIE.id)
    [r] = await poller.check_now([w.id])
    assert r.state == "open_city" and r.alerts_sent == 1
    assert r.line == "<b>Dune: Part Three</b>: open in Bengaluru, not at your theatres yet"
    assert provider.kwargs[-1]["all_dates"] is True  # same params as the main cycle
    await poller.run_once()
    assert len(rec.sent) == 1 and store.city_marks == [[w.id]]


async def test_check_now_open_theatres_then_cycle_does_not_repeat(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 200, 45), fav(BROADWAY))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850), show(TOMORROW_1850))
    provider.set_shows(BROADWAY, show(TOMORROW_1850))

    [r] = await poller.check_now([w.id])
    assert r.state == "open_theatres" and r.alerts_sent == 2
    assert r.line == (
        "<b>Dune: Part Three</b>: open at Miraj Cinemas: SRK Mall (up to ₹200), "
        "Broadway Cinemas: Coimbatore"
    )
    await poller.run_once()
    await poller.run_window_once()
    assert len(rec.sent) == 2

    [again] = await poller.check_now([w.id])
    assert again.state == "open_theatres" and again.alerts_sent == 0


async def test_check_now_waiting_show(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 200, 45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TOMORROW_1850))
    [r] = await poller.check_now([w.id])
    assert r.state == "waiting_show" and r.alerts_sent == 0
    assert r.line == (
        "<b>Dune: Part Three</b>: Miraj Cinemas: SRK Mall has shows; "
        "I'll alert you 45 min before each one with tickets up to ₹200"
    )
    assert rec.sent == []


async def test_check_now_fills_cache_for_window_pass(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850, available=False))
    poller.clock.now = at(17, 0)
    await poller.check_now([w.id])

    provider.set_shows(MIRAJ, show(TODAY_1850))
    poller.clock.now = at(18, 10)
    summary = await poller.run_window_once()
    assert summary.show_alerts == 1


async def test_check_now_errors_not_counted_for_admin(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    provider.fail = ProviderError("blocked")
    for _ in range(5):
        [r] = await poller.check_now([w.id])
        assert r.state == "error"
        assert r.line == "<b>Dune: Part Three</b>: couldn't check FakeShow just now"
    await poller.run_once()
    await poller.run_once()
    assert rec.admin == []  # 2 failing cycles, below the threshold of 3


async def test_check_now_groups_by_target_in_order(env):
    store, provider, rec, poller = env
    a = store.add(1, MOVIE)
    b = store.add(1, OTHER)
    c = store.add(2, MOVIE)
    provider.open.add(OTHER.id)
    result = await poller.check_now([c.id, b.id, a.id])
    assert [r.watch_id for r in result] == [c.id, b.id, a.id]
    assert [r.state for r in result] == ["not_open", "open_city", "not_open"]
    assert sorted(provider.calls) == [MOVIE.id, OTHER.id]  # one request per target


async def test_check_now_never_raises(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)

    def boom(watch_id: int):
        raise RuntimeError("db down")

    store.get_watch = boom  # type: ignore[method-assign]
    [r] = await poller.check_now([w.id])
    assert r.state == "error"


# --- concurrency ----------------------------------------------------------------------------


class GatedProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.entered = 0

    async def check_booking(self, *args, **kwargs):
        self.entered += 1
        await self.gate.wait()
        return await super().check_booking(*args, **kwargs)


@pytest.mark.parametrize("case", ["no_favourites", "open_rule", "per_show", "city"])
async def test_concurrent_run_once_and_check_now_send_once(case):
    store, provider, rec = FakeStore(), GatedProvider(), Recorder()
    poller = make_poller(store, provider, rec)
    w = store.add(1, MOVIE)
    provider.open.add(MOVIE.id)
    if case == "open_rule":
        store.set_favourites(1, fav(BROADWAY))
        provider.set_shows(BROADWAY, show(TOMORROW_1850))
    elif case == "per_show":
        store.set_favourites(1, fav(MIRAJ, before=45))
        provider.set_shows(MIRAJ, show(TODAY_1850))
    elif case == "city":
        store.set_favourites(1, fav(BROADWAY))

    cycle = asyncio.create_task(poller.run_once())
    check = asyncio.create_task(poller.check_now([w.id]))
    window = asyncio.create_task(poller.run_window_once())
    for _ in range(10):
        await asyncio.sleep(0)
    assert provider.entered == 2  # both are waiting on the network, outside the lock
    provider.gate.set()
    _, [status], _ = await asyncio.gather(cycle, check, window)

    assert len(rec.sent) == 1
    assert status.state != "error"


# --- per-movie budgets ----------------------------------------------------------------------


def all_dates_by_movie(provider: FakeProvider) -> dict[str, bool]:
    return {mid: kw["all_dates"] for mid, kw in zip(provider.calls, provider.kwargs)}


def sent_to(rec: Recorder, chat_id: int) -> list[str]:
    return [text for cid, text, _ in rec.sent if cid == chat_id]


async def test_per_movie_budget_same_theatre_two_movies(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)  # own ₹200 budget at Miraj
    store.add(1, OTHER)  # Miraj's ₹100 default
    store.set_favourites(1, fav(MIRAJ, 100, prices={MOVIE.id: 200}))
    provider.open.update({MOVIE.id, OTHER.id})
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((101, 200),)))  # for both movies

    summary = await poller.run_once()
    assert all_dates_by_movie(provider) == {MOVIE.id: True, OTHER.id: True}
    assert summary.theatre_alerts == 1 and summary.city_alerts == 1
    dune, tom = sent_to(rec, 1)
    assert "<b>Dune: Part Three</b> at your theatres" in dune
    assert "• Miraj Cinemas: SRK Mall · tickets up to ₹200\n   Thu 17 Dec: 6:50 PM" in dune
    assert "Tom &amp; Jerry &lt;3</b> in Bengaluru, but not yet at your theatres" in tom


async def test_per_movie_any_price_overrides_default(env):
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 100, prices={MOVIE.id: None}))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((201, 300),)))

    summary = await poller.run_once()
    assert provider.kwargs[-1]["all_dates"] is False  # "any price": first date is enough
    assert summary.theatre_alerts == 1
    [text] = sent_to(rec, 1)
    # no price suffix on the theatre line; the times follow underneath
    assert text.endswith("• Miraj Cinemas: SRK Mall\n   Thu 17 Dec: 6:50 PM")
    assert store.watches[w.id].notified_at


async def test_per_movie_budget_at_theatre_without_default(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)  # own ₹150 budget
    store.add(1, OTHER)  # no limit at all
    store.set_favourites(1, fav(MIRAJ, prices={MOVIE.id: 150}))
    provider.open.update({MOVIE.id, OTHER.id})
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((201, 300),)))

    summary = await poller.run_once()
    assert all_dates_by_movie(provider) == {MOVIE.id: True, OTHER.id: False}
    assert summary.theatre_alerts == 1 and summary.city_alerts == 1
    dune, tom = sent_to(rec, 1)
    assert "Dune: Part Three</b> in Bengaluru, but not yet at your theatres" in dune
    assert "Tom &amp; Jerry &lt;3</b> at your theatres" in tom and "tickets up to" not in tom

    # A show within Dune's own budget now matches.
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((101, 200),)), movie=MOVIE)
    summary = await poller.run_once()
    assert summary.theatre_alerts == 1
    assert (
        "• Miraj Cinemas: SRK Mall · tickets up to ₹150\n   Thu 17 Dec: 6:50 PM"
        in rec.sent[-1][1]
    )


async def test_per_movie_lower_budget_than_default(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(MIRAJ, None, prices={MOVIE.id: 100}))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((101, 200),)))
    summary = await poller.run_once()
    assert summary.theatre_alerts == 0 and summary.city_alerts == 1


async def test_two_users_one_target_different_budgets(env):
    store, provider, rec, poller = env
    a = store.add(1, MOVIE)
    b = store.add(2, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 100, prices={MOVIE.id: 200}))
    store.set_favourites(2, fav(MIRAJ, 100))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((101, 200),)))

    summary = await poller.run_once()
    assert summary.checked == 1 and provider.kwargs[-1]["all_dates"] is True
    assert "tickets up to ₹200" in sent_to(rec, 1)[0]
    assert "not yet at your theatres" in sent_to(rec, 2)[0]
    assert store.watches[a.id].notified_at and store.watches[b.id].notified_at is None


async def test_window_pass_uses_per_movie_price(env):
    store, provider, rec, poller = env
    a = store.add(1, MOVIE)  # own ₹300 budget: the ₹201-300 show is worth a request
    store.add(1, OTHER)  # ₹100 default: same show is skipped
    b = store.add(2, MOVIE)  # another user, ₹100 default for Dune: skipped
    store.set_favourites(1, fav(MIRAJ, 100, 45, prices={MOVIE.id: 300}))
    store.set_favourites(2, fav(MIRAJ, 100, 45))
    provider.open.update({MOVIE.id, OTHER.id})
    provider.set_shows(MIRAJ, show(TODAY_1850, bands=((201, 300),)))

    poller.clock.now = at(17, 0)
    await poller.run_once()
    # Not due yet. Only the over-limit watches see no matching show, so only they get the city alert.
    assert sorted((cid, "not yet at your theatres" in t) for cid, t, _ in rec.sent) == [
        (1, True), (2, True)
    ]
    assert "Tom &amp; Jerry" in sent_to(rec, 1)[0]
    rec.sent.clear()
    provider.calls.clear()
    provider.kwargs.clear()

    poller.clock.now = at(18, 2)
    [target] = [t for t in store.pending_targets() if t.movie.id == MOVIE.id]
    pick = poller._window_pick(target, poller._cache[("fake", "BANG", MOVIE.id)], poller.clock())
    assert pick == (("SRMJ",), ("2026-12-16",), [a.id])
    assert b.id not in pick[2]

    summary = await poller.run_window_once()
    assert summary.checked == 1 and provider.calls == [MOVIE.id]

    poller.clock.now = at(18, 8)
    summary = await poller.run_window_once()
    assert summary.show_alerts == 1 and provider.calls == [MOVIE.id, MOVIE.id]
    [(chat, text, _)] = rec.sent
    assert chat == 1
    assert text.startswith("⏰ Tickets up to ₹300 are available for <b>Dune: Part Three</b>")


async def test_check_now_lines_use_per_movie_price(env):
    store, provider, rec, poller = env
    open_rule = store.add(1, MOVIE)
    per_show = store.add(2, MOVIE)
    store.set_favourites(1, fav(MIRAJ, 100, prices={MOVIE.id: 200}), fav(BROADWAY, 100))
    store.set_favourites(2, fav(MIRAJ, 100, 45, prices={MOVIE.id: 200}))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TOMORROW_1850, bands=((101, 200),)))
    provider.set_shows(BROADWAY, show(TOMORROW_1850))  # no bands: matches any limit

    r1, r2 = await poller.check_now([open_rule.id, per_show.id])
    assert provider.kwargs[-1]["all_dates"] is True
    assert r1.state == "open_theatres"
    assert r1.line == (
        "<b>Dune: Part Three</b>: open at Miraj Cinemas: SRK Mall (up to ₹200), "
        "Broadway Cinemas: Coimbatore (up to ₹100)"
    )
    assert r2.state == "waiting_show"
    assert r2.line == (
        "<b>Dune: Part Three</b>: Miraj Cinemas: SRK Mall has shows; "
        "I'll alert you 45 min before each one with tickets up to ₹200"
    )


# --- can_notify: chats the admin blocked -------------------------------------------------------


def blocking(poller: Poller, blocked: set[int]) -> dict[int, int]:
    """Make `poller` skip the chats in `blocked` (a live set); returns per-chat call counts."""
    calls: dict[int, int] = {}

    def can_notify(chat_id: int) -> bool:
        calls[chat_id] = calls.get(chat_id, 0) + 1
        return chat_id not in blocked

    poller.can_notify = can_notify
    return calls


def test_can_notify_defaults_to_everyone():
    store, provider, rec = FakeStore(), FakeProvider(), Recorder()
    poller = Poller(store, {"fake": provider}, rec.notify, rec.admin_alert)
    assert poller.can_notify(123) is True


async def test_blocked_chat_skipped_on_shared_target(env):
    store, provider, rec, poller = env
    allowed, blocked = store.add(1, MOVIE), store.add(2, MOVIE)
    store.set_favourites(1, fav(MIRAJ))
    store.set_favourites(2, fav(MIRAJ), fav(BROADWAY, 200))  # a budget would force all_dates
    provider.open.add(MOVIE.id)
    provider.open_at(MIRAJ)
    provider.open_at(BROADWAY)
    blocking(poller, {2})

    summary = await poller.run_once()

    assert summary.checked == 1 and summary.errors == 0
    # Miraj is still wanted by chat 1; Broadway only by the blocked chat.
    assert provider.kwargs == [{"theatres": ("SRMJ",), "all_dates": False, "dates": ()}]
    assert [chat for chat, _, _ in rec.sent] == [1]
    assert store.records == [(allowed.id, (("SRMJ", "open"),))]
    assert store.watches[allowed.id].notified_at is not None
    assert store.watches[blocked.id].notified_at is None
    assert store.watches[blocked.id].city_notified_at is None


async def test_all_chats_blocked_no_request_and_no_errors(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.add(2, MOVIE)
    store.add(2, OTHER)
    provider.fail = ProviderError("would fail if asked")
    blocking(poller, {1, 2})

    for _ in range(FAILURE_ALERT_THRESHOLD + 1):
        summary = await poller.run_once()
        assert (summary.checked, summary.errors, summary.opened) == (0, 0, 0)
    assert provider.calls == [] and rec.sent == [] and rec.admin == []


async def test_one_blocked_target_does_not_stop_others_or_pause(env):
    store, provider, rec, _ = env
    pauses: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        pauses.append(seconds)

    poller = Poller(store, {"fake": provider}, rec.notify, rec.admin_alert,
                    delay_range=(1, 3), sleep=fake_sleep, clock=Clock())
    store.add(2, MOVIE)  # blocked chat's target comes first
    store.add(1, OTHER)
    provider.open.update({MOVIE.id, OTHER.id})
    blocking(poller, {2})

    summary = await poller.run_once()

    assert provider.calls == [OTHER.id] and summary.checked == 1
    assert pauses == []  # only one request, so no pause between requests
    assert [chat for chat, _, _ in rec.sent] == [1]


async def test_unblocking_resumes_alerts_with_nothing_marked_meanwhile(env):
    store, provider, rec, poller = env
    final = store.add(1, MOVIE)  # no favourites: final alert
    theatres = store.add(2, MOVIE)  # Miraj open: "open at your theatres"
    city = store.add(3, MOVIE)  # Broadway not open: the city alert
    store.set_favourites(2, fav(MIRAJ))
    store.set_favourites(3, fav(BROADWAY))
    provider.open.add(MOVIE.id)
    provider.open_at(MIRAJ)
    blocked = {1, 2, 3}
    blocking(poller, blocked)

    for _ in range(2):
        summary = await poller.run_once()
        assert summary.checked == 0
    assert rec.sent == [] and store.records == [] and store.city_marks == []
    assert all(w.notified_at is None and w.city_notified_at is None for w in store.watches.values())

    blocked.clear()
    summary = await poller.run_once()

    assert summary.checked == 1
    assert sorted(chat for chat, _, _ in rec.sent) == [1, 2, 3]
    assert store.watches[final.id].notified_at is not None
    assert store.watches[theatres.id].notified_at is not None
    assert store.records == [(theatres.id, (("SRMJ", "open"),))]
    assert store.watches[city.id].city_notified_at is not None
    assert store.watches[city.id].notified_at is None


async def test_window_pass_respects_can_notify(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    second = store.add(2, MOVIE)
    store.set_favourites(1, fav(MIRAJ, before=45))
    store.set_favourites(2, fav(BROADWAY, before=45))
    provider.open.add(MOVIE.id)
    provider.set_shows(MIRAJ, show(TODAY_1850))
    provider.set_shows(BROADWAY, show(TODAY_1850))

    poller.clock.now = at(17, 0)
    await poller.run_once()  # fills the cache; nothing is due yet
    assert rec.sent == []
    provider.kwargs.clear()
    blocked = {2}
    blocking(poller, blocked)

    poller.clock.now = at(18, 8)
    summary = await poller.run_window_once()
    assert summary.checked == 1 and summary.show_alerts == 1
    assert provider.kwargs == [{"theatres": ("SRMJ",), "all_dates": False, "dates": ("2026-12-16",)}]
    assert [chat for chat, _, _ in rec.sent] == [1]
    assert store.sent.get(second.id) is None

    # Chat 1 has had its alert; chat 2 is blocked: nothing left worth a request.
    poller.clock.now = at(18, 10)
    assert (await poller.run_window_once()).checked == 0

    blocked.clear()
    poller.clock.now = at(18, 12)
    summary = await poller.run_window_once()
    assert summary.show_alerts == 1 and provider.kwargs[-1]["theatres"] == ("BWCB",)
    assert [chat for chat, _, _ in rec.sent] == [1, 2]
    assert store.sent[second.id] == {("BWCB", TODAY_1850)}


async def test_can_notify_asked_once_per_chat_per_pass(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.add(1, OTHER)
    store.add(2, MOVIE)
    provider.open.update({MOVIE.id, OTHER.id})
    calls = blocking(poller, set())

    await poller.run_once()
    assert calls == {1: 1, 2: 1}
    assert len(rec.sent) == 3


async def test_can_notify_exception_counts_as_blocked(env, caplog):
    store, provider, rec, poller = env
    ok, broken = store.add(1, MOVIE), store.add(2, MOVIE)
    provider.open.add(MOVIE.id)

    def can_notify(chat_id: int) -> bool:
        if chat_id == 2:
            raise RuntimeError("settings unreadable")
        return True

    poller.can_notify = can_notify
    with caplog.at_level("WARNING", logger="moviebot.poller"):
        summary = await poller.run_once()

    assert summary.errors == 0 and summary.notified == 1
    assert [chat for chat, _, _ in rec.sent] == [1]
    assert store.watches[ok.id].notified_at is not None
    assert store.watches[broken.id].notified_at is None
    assert any(r.levelname == "WARNING" and "can_notify" in r.getMessage() for r in caplog.records)


async def test_admin_alert_explains_bot_protection_block(env):
    from moviebot.providers.base import ProviderBlocked

    store, provider, rec, poller = env
    store.add(1, MOVIE)
    provider.fail = ProviderBlocked("showtimes: blocked by Cloudflare challenge (HTTP 403)")
    for _ in range(3):
        await poller.run_once()
    [alert] = rec.admin
    assert "bot protection" in alert and "home connection" in alert


async def test_admin_alert_for_plain_errors_has_no_block_note(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    provider.fail = ProviderError("showtimes: HTTP 500")
    for _ in range(3):
        await poller.run_once()
    [alert] = rec.admin
    assert "bot protection" not in alert


# --- showtimes in alerts, urgency, format filter and quiet hours ------------------------------


def test_format_times_lists_bookable_times_only():
    shows = (
        show(TODAY_1910),
        show(TODAY_1850),
        show("2026-12-16T22:30:00+05:30", available=False),  # sold out: not offered
        show(TOMORROW_1850),  # another date
    )
    assert format_times(shows, "2026-12-16") == "6:50 PM, 7:10 PM"
    assert format_times(shows, "2026-12-17") == "6:50 PM"
    assert format_times(shows, "2026-12-25") == ""
    # a date whose only show is sold out reads as no times, not as a blank line
    assert format_times((show(TODAY_1850, available=False),), "2026-12-16") == ""


def test_format_times_caps_and_dedupes():
    many = tuple(show(f"2026-12-16T{h:02d}:00:00+05:30") for h in range(9, 23))
    text = format_times(many, "2026-12-16")
    assert text.startswith("9:00 AM, 10:00 AM") and text.endswith("+9 more")
    assert text.count(",") == 4  # MAX_TIMES_LISTED of them
    # two screens at the same minute are one time to the user
    twice = (show(TODAY_1850, screen="GOLD"), show(TODAY_1850, screen="IMAX"))
    assert format_times(twice, "2026-12-16") == "6:50 PM"


def test_open_alert_lists_the_first_date_times_and_price():
    st = replace(
        status_with((ORION, (show(TODAY_1850, bands=((301, 400),)), show(TODAY_1910)))),
        show_dates=("2026-12-16", "2026-12-17"),
    )
    text = format_open_alert(MOVIE, CITY, "FakeShow", st)
    assert "Wed 16 Dec: 6:50 PM, 7:10 PM · from ₹301" in text
    assert "Also showing: Thu 17 Dec" in text
    assert "Shows on:" not in text  # the detailed line replaces the date summary


def test_open_alert_falls_back_to_dates_without_shows():
    """A provider that reports dates but no parsed shows still gets a usable alert."""
    text = format_open_alert(MOVIE, CITY, "FakeShow", BookingStatus(open=True, show_dates=("2026-12-16",)))
    assert "Shows on: Wed 16 Dec" in text and ":" in text
    # and one with no dates at all says nothing more than the headline
    bare = format_open_alert(MOVIE, CITY, "FakeShow", BookingStatus(open=True))
    assert bare.endswith("on FakeShow") and "\n" not in bare


def test_urgency_hint_in_alerts():
    filling = show(TODAY_1850, availability=AVAILABILITY_FILLING_FAST)
    almost = show(TODAY_1910, availability=AVAILABILITY_ALMOST_FULL)
    st = status_with((ORION, (filling,)))
    assert "⚡ filling fast" in format_open_alert(MOVIE, CITY, "FakeShow", st)
    # the worst state across the date wins
    both = status_with((ORION, (filling, almost)))
    text = format_open_alert(MOVIE, CITY, "FakeShow", both)
    assert "⚡ almost full" in text and "filling fast" not in text
    # a provider that says nothing gets no hint
    assert "⚡" not in format_open_alert(MOVIE, CITY, "FakeShow", status_with((ORION, (show(TODAY_1850),))))


def test_theatre_alert_shows_times_and_the_rule():
    st = status_with((ORION, (show(TODAY_1850, bands=((101, 200),), screen="IMAX"),)))
    plan = ev(st, [fav(ORION, 200, formats=("IMAX",))])
    assert kinds(plan) == [THEATRES_ALERT]
    assert (
        "• PVR: Orion Mall, Dr Rajkumar Road · IMAX · tickets up to ₹200\n   Wed 16 Dec: 6:50 PM"
        in plan.messages[0].text
    )


# --- screen-format filter ---------------------------------------------------------------------


@pytest.mark.parametrize(("screen", "formats", "expected"), [
    ("IMAX", ("IMAX",), True),
    ("GOLD", ("IMAX",), False),
    ("LASER ATMOS", ("ATMOS",), True),       # substring, any spelling
    ("4K DOLBY  ATMOS", ("ATMOS",), True),
    ("imax laser", ("IMAX",), True),         # case-insensitive
    ("GOLD", ("IMAX", "GOLD"), True),        # any of several
    (None, ("IMAX",), True),                 # unlabelled: never hide a booking
    ("", ("IMAX",), True),
    ("GOLD", (), True),                      # no filter
])
def test_format_ok(screen, formats, expected):
    assert format_ok(show(TODAY_1850, screen=screen), formats) is expected


def test_format_filter_decides_the_alert():
    gold_only = status_with((ORION, (show(TODAY_1850, screen="GOLD"),)))
    imax = fav(ORION, formats=("IMAX",))
    # IMAX wanted, only GOLD showing: open in the city, not at your theatres
    plan = ev(gold_only, [imax])
    assert kinds(plan) == [CITY_ALERT] and not plan.mark_notified
    # the same theatre with an IMAX show does alert
    with_imax = status_with((ORION, (show(TODAY_1850, screen="GOLD"), show(TODAY_1910, screen="IMAX"),)))
    plan = ev(with_imax, [imax])
    assert kinds(plan) == [THEATRES_ALERT]
    assert "7:10 PM" in plan.messages[0].text and "6:50 PM" not in plan.messages[0].text


def test_format_filter_applies_to_per_show_alerts():
    st = status_with((ORION, (show(TODAY_1850, screen="GOLD"),)))
    plan = ev(st, [fav(ORION, before=45, formats=("IMAX",))])
    # No show-time alert for a GOLD show when IMAX was asked for; the user still hears that
    # it opened in the city, which is the normal "not at your theatres" path.
    assert kinds(plan) == [CITY_ALERT]
    ok = status_with((ORION, (show(TODAY_1850, screen="IMAX LASER"),)))
    assert kinds(ev(ok, [fav(ORION, before=45, formats=("IMAX",))])) == [SHOW_ALERT]


def test_describe_includes_formats():
    assert fav(ORION, 200, formats=("IMAX",)).describe() == "IMAX · up to ₹200 · when bookings open"
    assert fav(ORION, before=45, formats=("IMAX", "ATMOS")).describe() == (
        "IMAX / ATMOS · any price · 45 min before each show")
    assert fav(ORION).describe() == "any price · when bookings open"


# --- quiet hours --------------------------------------------------------------------------------


@pytest.mark.parametrize(("window", "hh", "mm", "expected"), [
    ((1320, 480), 23, 0, True),    # 22:00-08:00 crosses midnight
    ((1320, 480), 2, 0, True),
    ((1320, 480), 9, 0, False),
    ((1320, 480), 22, 0, True),    # inclusive at the start
    ((1320, 480), 8, 0, False),    # exclusive at the end: alerts resume on the minute
    ((540, 1020), 12, 0, True),    # 09:00-17:00, a same-day window
    ((540, 1020), 8, 59, False),
    (None, 3, 0, False),           # no window set
])
def test_in_quiet_hours(window, hh, mm, expected):
    assert in_quiet_hours(window, at(hh, mm)) is expected


def test_in_quiet_hours_converts_to_local_time():
    """The poller's clock is UTC; the window is Indian local time."""
    utc_2330 = datetime(2026, 12, 16, 23, 30, tzinfo=UTC)  # 05:00 IST the next morning
    assert in_quiet_hours((1320, 480), utc_2330) is True   # inside 22:00-08:00 IST
    assert in_quiet_hours((0, 60), utc_2330) is False      # not inside 00:00-01:00 IST


async def test_quiet_hours_hold_the_alert_and_keep_the_watch(env):
    """A held alert must not end the watch: the next cycle after the window sends it."""
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.quiet[1] = (17 * 60, 20 * 60)  # covers NOW (18:08 IST)
    provider.open.add(MOVIE.id)

    summary = await poller.run_once()
    assert rec.sent == [] and summary.held == 1 and summary.notified == 0
    assert store.watches[w.id].notified_at is None  # still owed an alert

    # Outside the window the same watch is alerted and finished.
    poller.clock = Clock(at(21, 0))
    summary = await poller.run_once()
    assert summary.held == 0 and len(rec.sent) == 1
    assert "Bookings are open" in rec.sent[0][1]
    assert store.watches[w.id].notified_at


async def test_quiet_hours_do_not_hold_show_alerts(env):
    """A per-show alert held until morning would arrive after the show; send it anyway."""
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.set_favourites(1, fav(ORION, before=45))
    store.quiet[1] = (17 * 60, 20 * 60)  # covers NOW
    provider.open.add(MOVIE.id)
    provider.set_shows(ORION, show(TODAY_1850))

    summary = await poller.run_once()
    assert summary.held == 0 and len(rec.sent) == 1
    assert "Tickets" in rec.sent[0][1] and "6:50 PM" in rec.sent[0][1]


async def test_quiet_hours_are_per_chat(env):
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    store.add(2, MOVIE)
    store.quiet[1] = (17 * 60, 20 * 60)  # chat 1 only
    provider.open.add(MOVIE.id)

    summary = await poller.run_once()
    assert [chat for chat, _, _ in rec.sent] == [2]
    assert summary.held == 1 and summary.notified == 1


async def test_check_now_ignores_quiet_hours(env):
    """/check and the /watch pick are the user asking right now."""
    store, provider, rec, poller = env
    w = store.add(1, MOVIE)
    store.quiet[1] = (17 * 60, 20 * 60)  # covers NOW
    provider.open.add(MOVIE.id)

    [status] = await poller.check_now([w.id])
    assert status.alerts_sent == 1 and len(rec.sent) == 1


async def test_unreadable_quiet_hours_do_not_hold_the_alert(env):
    """A database hiccup must not silently withhold alerts."""
    store, provider, rec, poller = env
    store.add(1, MOVIE)
    provider.open.add(MOVIE.id)

    def boom(chat_id):
        raise RuntimeError("database is locked")

    store.get_quiet_hours = boom
    summary = await poller.run_once()
    assert len(rec.sent) == 1 and summary.held == 0
