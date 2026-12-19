"""Offline tests for the BookMyShow provider, fed with trimmed real responses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from moviebot.models import City, Movie, Theatre
from moviebot.providers import bookmyshow as bms
from moviebot.providers.base import ProviderError

FIXTURES = Path(__file__).parent / "fixtures" / "bookmyshow"
BANG = City(code="BANG", name="Bengaluru", slug="bengaluru")
AVENGERS = Movie(
    id="ET00439706",
    title="Avengers: Doomsday",
    url="https://in.bookmyshow.com/movies/bengaluru/avengers-doomsday/ET00439706",
)
THE_MAZE = Movie(
    id="ET00526656", title="The Maze", url="https://in.bookmyshow.com/movies/bengaluru/the-maze/ET00526656"
)


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- regions / find_city


@pytest.fixture(scope="module")
def regions():
    return bms.parse_regions(load("regions.json"))


def test_parse_regions(regions):
    codes = [r.city.code for r in regions]
    assert codes[0] == "MUMBAI"  # top cities first
    assert codes.count("BANG") == 1  # BANG is listed in both TopCities and OtherCities
    bang = next(r for r in regions if r.city.code == "BANG")
    assert bang.city == BANG
    mumbai = next(r for r in regions if r.city.code == "MUMBAI")
    assert "bombay" in mumbai.aliases


@pytest.mark.parametrize("bad", [{}, {"BookMyShow": {"TopCities": "x"}}, {"BookMyShow": {}}, [], None])
def test_parse_regions_bad_shape(bad):
    with pytest.raises(ProviderError):
        bms.parse_regions(bad)


@pytest.mark.parametrize(
    ("query", "code"),
    [
        ("bangalore", "BANG"),
        ("Bengaluru", "BANG"),
        ("  BENGALURU ", "BANG"),
        ("bang", "BANG"),  # region code
        ("beng", "BANG"),  # prefix
        ("bombay", "MUMBAI"),
        ("Mumbai", "MUMBAI"),
        ("gurgaon", "NCR"),
        ("noida", "NCR"),
        ("madras", "CHEN"),
        ("cochin", "KOCH"),
    ],
)
def test_match_cities_best_first(regions, query, code):
    assert bms.match_cities(regions, query)[0].code == code


def test_match_cities_substring_and_miss(regions):
    assert "UDG" in [c.code for c in bms.match_cities(regions, "algur")]  # Udalguri
    assert bms.match_cities(regions, "atlantis") == []
    assert bms.match_cities(regions, "   ") == []


# ---------------------------------------------------------------- listings / search


def test_parse_listing_now_showing():
    movies = bms.parse_listing(load("now_showing.json"))
    assert len(movies) == len({m.id for m in movies}) > 0
    avengers = next(m for m in movies if m.id == "ET00439706")
    assert avengers.title == "Avengers: Doomsday"
    assert avengers.url == AVENGERS.url
    assert avengers.language == "English, Hindi, Tamil, Telugu"
    assert all(m.id.startswith("ET00") for m in movies)  # promo "Coming soon" card skipped


def test_parse_listing_upcoming():
    movies = bms.parse_listing(load("upcoming.json"))
    maze = next(m for m in movies if m.id == THE_MAZE.id)
    assert maze.title == "The Maze"
    assert maze.language == "Telugu"
    assert maze.url == THE_MAZE.url


def test_parse_listing_empty_layout():
    assert bms.parse_listing(load("listing_empty.json")) == []


@pytest.mark.parametrize("bad", [{}, {"listings": None}, "x", None])
def test_parse_listing_bad_shape(bad):
    with pytest.raises(ProviderError):
        bms.parse_listing(bad)


def test_parse_search_keeps_only_theatrical_movies():
    movies = bms.parse_search(load("search_maze.json"), "bengaluru")
    ids = [m.id for m in movies]
    assert ids[0] == "ET00526656"
    assert "ET00377016" not in ids  # "Maze", streaming only
    assert "ET00463218" not in ids  # a kids workshop event
    assert all(m.id.startswith("ET00") for m in movies)  # people dropped
    assert movies[0].url == THE_MAZE.url  # rewritten to the city page
    assert movies[0].language == "Telugu"


def test_parse_search_bad_shape():
    with pytest.raises(ProviderError):
        bms.parse_search({"metadata": {}}, "bengaluru")


def test_rank_movies():
    pool = (
        bms.parse_listing(load("now_showing.json"))
        + bms.parse_listing(load("upcoming.json"))
        + bms.parse_search(load("search_maze.json"), "bengaluru")
    )
    assert bms.rank_movies("maze", pool)[0].id == THE_MAZE.id
    assert bms.rank_movies("AVENGERS", pool)[0].id == AVENGERS.id
    assert bms.rank_movies("dune three", pool)[0].title == "Dune: Part Three"
    assert bms.rank_movies("zzzz", pool) == []
    assert bms.rank_movies("", pool) == []
    many = [Movie(id=f"ET0000{i:04d}", title=f"Film {i}") for i in range(20)]
    assert len(bms.rank_movies("film", many + many)) == 10


# ---------------------------------------------------------------- showtimes


def test_parse_showtimes_open():
    status = bms.parse_showtimes(load("showtimes_open.json"), AVENGERS.id)
    assert status.open is True
    assert status.theatre_count == 3
    assert status.show_dates[0] == "2026-12-17"
    assert len(status.show_dates) == 8
    assert list(status.show_dates) == sorted(status.show_dates)


def test_parse_showtimes_not_open():
    status = bms.parse_showtimes(load("showtimes_not_open.json"), THE_MAZE.id)
    assert status.open is False
    assert status.theatre_count == 0
    assert status.show_dates == ()


def test_parse_showtimes_wrong_event():
    with pytest.raises(ProviderError, match="not ET00000001"):
        bms.parse_showtimes(load("showtimes_open.json"), "ET00000001")


def test_parse_showtimes_venues_without_shows_is_unknown():
    data = load("showtimes_open.json")
    for widget in data["data"]["showtimeWidgets"]:
        for group in widget["data"]:
            for venue in group.get("data", []) if isinstance(group, dict) else []:
                for section in venue.get("showtimesSections", []):
                    section["showtimes"] = []
    with pytest.raises(ProviderError):
        bms.parse_showtimes(data, AVENGERS.id)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        None,
        {"data": {}},  # no venues and no "no shows" error: can't tell
        {"data": {"showtimeWidgets": []}, "metadata": {}},
        {"data": {}, "metadata": {"error": {"errorCode": "9.9.9", "message": "Something went wrong"}}},
    ],
)
def test_parse_showtimes_unknown_raises(bad):
    with pytest.raises(ProviderError):
        bms.parse_showtimes(bad, AVENGERS.id)


# ---------------------------------------------------------------- raw responses


def test_cloudflare_challenge_raises():
    html = (FIXTURES / "cloudflare_challenge.html").read_text(encoding="utf-8")
    for status in (403, 200, 503):
        with pytest.raises(ProviderError, match="Cloudflare"):
            bms.parse_json_response(status, html, content_type="text/html")
    with pytest.raises(ProviderError, match="Cloudflare"):
        bms.parse_json_response(403, "", cf_mitigated="challenge")


def test_non_json_and_http_errors_raise():
    with pytest.raises(ProviderError, match="non-JSON"):
        bms.parse_json_response(200, "<html><body>hi</body></html>", content_type="text/html")
    with pytest.raises(ProviderError, match="non-JSON"):
        bms.parse_json_response(200, '{"truncated": ')
    with pytest.raises(ProviderError, match="x-bms-id"):
        bms.parse_json_response(500, '{"message":"Null Value Returned for Field: x-bms-id"}')
    with pytest.raises(ProviderError, match="HTTP 429"):
        bms.parse_json_response(429, "")
    assert bms.parse_json_response(200, '{"ok": 1}') == {"ok": 1}


def test_booking_url():
    assert bms.booking_url(AVENGERS, BANG, "20261217") == (
        "https://in.bookmyshow.com/movies/bengaluru/avengers-doomsday/buytickets/ET00439706/20261217"
    )
    assert bms.booking_url(THE_MAZE, BANG) == THE_MAZE.url
    assert bms.booking_url(Movie(id="ET00000001", title="X"), BANG).endswith("/explore/movies-bengaluru")


def test_safe_url_rejects_other_hosts():
    assert bms._safe_url("https://evil.example/movies/x/ET00000001") is None
    assert bms._safe_url("javascript:alert(1)") is None
    assert bms._safe_url(AVENGERS.url) == AVENGERS.url


# ---------------------------------------------------------------- provider wiring (no network)


async def test_check_booking_uses_showtimes(monkeypatch):
    provider = bms.BookMyShowProvider()
    calls = []

    async def fake_api_get(url, city, *, what, params=None):
        calls.append((url, params))
        return load("showtimes_open.json") if params["etCodes"] == AVENGERS.id else load("showtimes_not_open.json")

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    opened = await provider.check_booking(AVENGERS, BANG)
    assert opened.open is True
    assert opened.url.endswith("/avengers-doomsday/buytickets/ET00439706/20261217")
    closed = await provider.check_booking(THE_MAZE, BANG)
    assert closed.open is False
    assert closed.url == THE_MAZE.url
    assert calls[0][0] == bms.SHOWTIMES_URL and calls[0][1]["regionCode"] == "BANG"
    await provider.aclose()


async def test_check_booking_rejects_bad_input():
    provider = bms.BookMyShowProvider()
    with pytest.raises(ProviderError):
        await provider.check_booking(Movie(id="12345", title="x"), BANG)
    with pytest.raises(ProviderError):
        await provider.check_booking(AVENGERS, City(code="BANG", name="B", slug="../etc"))
    await provider.aclose()  # no session was created; must not fail


async def test_search_movies_merges_listing_and_search(monkeypatch):
    provider = bms.BookMyShowProvider()

    async def fake_api_get(url, city, *, what, params=None):
        if url.endswith("/upcoming-movies-bengaluru"):
            return load("upcoming.json")
        if url.endswith("/movies-bengaluru"):
            return load("now_showing.json")
        if url == bms.SEARCH_URL:
            return load("search_maze.json")
        raise AssertionError(url)

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    results = await provider.search_movies("maze", BANG)
    assert [m.id for m in results] == [THE_MAZE.id]  # listing and search hit deduped
    assert (await provider.search_movies("avengers", BANG))[0].id == AVENGERS.id


async def test_search_movies_survives_search_failure(monkeypatch):
    provider = bms.BookMyShowProvider()

    async def fake_api_get(url, city, *, what, params=None):
        if url == bms.SEARCH_URL:
            raise ProviderError("search: HTTP 500")
        return load("upcoming.json") if "upcoming" in url else load("now_showing.json")

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    assert (await provider.search_movies("the maze", BANG))[0].id == THE_MAZE.id


async def test_search_movies_listing_failure_raises(monkeypatch):
    provider = bms.BookMyShowProvider()

    async def fake_api_get(url, city, *, what, params=None):
        raise ProviderError("now-showing listing: blocked by Cloudflare challenge (HTTP 403)")

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    with pytest.raises(ProviderError):
        await provider.search_movies("maze", BANG)


# ---------------------------------------------------------------- favourite theatres: showtimes


import copy  # noqa: E402

FIRST_DATE_CODES = {"PVOO", "IMMO", "CFBS"}  # venues in showtimes_open.json (2026-12-17)
LATER_DATE_CODES = {"TDCA", "VCTP", "MKBG"}  # venues in showtimes_second_date.json
STRIP = [f"202612{d}" for d in range(17, 25)]  # both fixtures' date strip


def later_date(date_code: str) -> dict:
    """showtimes_second_date.json re-dated to `date_code`, as the site answers dateCode=<date>."""
    data = copy.deepcopy(load("showtimes_second_date.json"))
    body = data["data"]
    body["additionalData"]["dateCode"] = date_code
    for item in body["topStickyWidgets"][0]["data"]:
        item["styleId"] = "date-selected" if item["id"] == date_code else "date-default"
    for group in body["showtimeWidgets"][1]["data"]:
        for venue in group["data"]:
            for section in venue["showtimesSections"]:
                for show in section["showtimes"]:
                    extra = show["additionalData"]
                    extra["showDateCode"] = date_code
                    extra["showDateTime"] = date_code + extra["showDateTime"][8:]
    return data


class FakeShowtimes:
    """Stands in for _api_get: first date from showtimes_open.json, later dates re-dated."""

    def __init__(self, later=later_date, first=None):
        self.dates: list[str] = []
        self.later = later
        self.first = first if first is not None else load("showtimes_open.json")

    async def __call__(self, url, city, *, what, params=None, extra_headers=None):
        assert url == bms.SHOWTIMES_URL and params["etCodes"] == AVENGERS.id
        self.dates.append(params["dateCode"])
        if params["dateCode"] == "":
            return self.first
        result = self.later(params["dateCode"])
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def provider():
    return bms.BookMyShowProvider()


def venue_codes(status) -> set[str]:
    return {v.theatre.code for v in status.venues}


def test_parse_showtimes_populates_venues():
    status = bms.parse_showtimes(load("showtimes_open.json"), AVENGERS.id)
    assert venue_codes(status) == FIRST_DATE_CODES
    orion = next(v for v in status.venues if v.theatre.code == "PVOO")
    assert orion.theatre.name == "PVR: Orion Mall, Dr Rajkumar Road"
    assert orion.dates == ("2026-12-17",)


def test_parse_second_date_page():
    page = bms.parse_showtimes_page(load("showtimes_second_date.json"), AVENGERS.id)
    assert page.date_code == "20261218"
    assert set(page.venues) == LATER_DATE_CODES
    assert page.show_dates == {"2026-12-18"}
    assert page.strip == STRIP


def test_venue_card_without_code_counts_but_is_not_listed():
    data = load("showtimes_open.json")
    card = data["data"]["showtimeWidgets"][1]["data"][0]["data"][0]
    card["id"] = ""
    card["additionalData"]["venueCode"] = None
    status = bms.parse_showtimes(data, AVENGERS.id)
    assert status.theatre_count == 3
    assert venue_codes(status) == FIRST_DATE_CODES - {"PVOO"}


async def test_check_booking_no_theatres_one_request(provider, monkeypatch):
    fake = FakeShowtimes()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG)
    assert fake.dates == [""]
    assert status.open is True
    assert venue_codes(status) == FIRST_DATE_CODES
    assert status.theatre_count == 3
    assert len(status.show_dates) == 8


async def test_check_booking_theatre_on_first_date_one_request(provider, monkeypatch):
    fake = FakeShowtimes()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG, theatres=["pvoo", "IMMO"])
    assert fake.dates == [""]
    assert {"PVOO", "IMMO"} <= venue_codes(status)
    assert status.url.endswith("/buytickets/ET00439706/20261217")


async def test_check_booking_theatre_on_later_date_is_fetched_and_merged(provider, monkeypatch):
    def later(date_code):  # the theatre only shows the movie from the 19th
        data = later_date(date_code)
        if date_code == "20261218":
            group = data["data"]["showtimeWidgets"][1]["data"][0]
            group["data"] = [v for v in group["data"] if v["id"] != "TDCA"]
        return data

    fake = FakeShowtimes(later)
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG, theatres=("TDCA", "PVOO"))
    assert fake.dates == ["", "20261218", "20261219"]  # stops once both are found
    tdca = next(v for v in status.venues if v.theatre.code == "TDCA")
    assert tdca.theatre.name == "Sri Thirumala 4K A/C Dolby Atmos: Agara"
    assert tdca.dates == ("2026-12-19",)
    vctp = next(v for v in status.venues if v.theatre.code == "VCTP")
    assert vctp.dates == ("2026-12-18", "2026-12-19")  # merged across dates
    assert venue_codes(status) == FIRST_DATE_CODES | LATER_DATE_CODES
    assert status.theatre_count == 6
    assert status.open is True
    assert status.show_dates[0] == "2026-12-17" and len(status.show_dates) == 8
    assert "3 dates checked" in status.detail
    assert status.url.endswith("/buytickets/ET00439706/20261217")  # still the first date


async def test_check_booking_theatre_never_found_scans_all_dates(provider, monkeypatch):
    fake = FakeShowtimes()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG, theatres=["ZZZZ"])
    assert fake.dates == ["", *STRIP[1:]]  # every enabled date, once
    assert status.open is True
    assert "ZZZZ" not in venue_codes(status)
    assert venue_codes(status) == FIRST_DATE_CODES | LATER_DATE_CODES
    tdca = next(v for v in status.venues if v.theatre.code == "TDCA")
    assert len(tdca.dates) == 7


async def test_check_booking_later_date_failure_raises(provider, monkeypatch):
    def later(date_code):
        return ProviderError("showtimes: HTTP 503") if date_code == "20261220" else later_date(date_code)

    fake = FakeShowtimes(later)
    monkeypatch.setattr(provider, "_api_get", fake)
    with pytest.raises(ProviderError, match="2026-12-20"):
        await provider.check_booking(AVENGERS, BANG, theatres=["ZZZZ"])
    assert fake.dates == ["", "20261218", "20261219", "20261220"]


async def test_check_booking_later_date_unparseable_raises(provider, monkeypatch):
    monkeypatch.setattr(provider, "_api_get", FakeShowtimes(lambda d: {"data": {}}))
    with pytest.raises(ProviderError):
        await provider.check_booking(AVENGERS, BANG, theatres=["ZZZZ"])


async def test_check_booking_site_ignoring_date_raises(provider, monkeypatch):
    # For a date it doesn't offer, the site quietly answers with the first date instead.
    monkeypatch.setattr(provider, "_api_get", FakeShowtimes(lambda d: load("showtimes_open.json")))
    with pytest.raises(ProviderError, match="asked for 2026-12-18"):
        await provider.check_booking(AVENGERS, BANG, theatres=["ZZZZ"])


async def test_check_booking_later_date_without_shows_is_fine(provider, monkeypatch):
    fake = FakeShowtimes(lambda d: load("showtimes_not_open.json") | {"data": {"additionalData": {}}})
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG, theatres=["ZZZZ"])
    assert status.open is True and venue_codes(status) == FIRST_DATE_CODES
    assert len(fake.dates) == 8


async def test_check_booking_caps_dates(provider, monkeypatch, caplog):
    first = load("showtimes_open.json")
    strip = first["data"]["topStickyWidgets"][0]["data"]
    for day in range(25, 32):  # 15 dates in the strip
        strip.append(copy.deepcopy(strip[-1]) | {"id": f"202612{day}", "styleId": "date-default"})
    fake = FakeShowtimes(first=first)
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG, theatres=["ZZZZ"])
    assert len(fake.dates) == bms.MAX_SHOWTIME_DATES
    assert status.open is True
    assert "stopped after 10 dates" in caplog.text


async def test_check_booking_not_open_with_theatres_one_request(provider, monkeypatch):
    fake = FakeShowtimes(first=load("showtimes_not_open.json"))
    monkeypatch.setattr(provider, "_api_get", fake)
    maze = Movie(id=AVENGERS.id, title="x", url=AVENGERS.url)
    status = await provider.check_booking(maze, BANG, theatres=["PVOO"])
    assert status.open is False and status.venues == ()
    assert fake.dates == [""]


async def test_check_booking_single_code_string(provider, monkeypatch):
    fake = FakeShowtimes()
    monkeypatch.setattr(provider, "_api_get", fake)
    await provider.check_booking(AVENGERS, BANG, theatres="PVOO")
    assert fake.dates == [""]


# ---------------------------------------------------------------- favourite theatres: search


@pytest.fixture(scope="module")
def cinemas():
    return bms.parse_cinemas(load("cinemas.json"))


def test_parse_cinemas(cinemas):
    assert len(cinemas) == 26
    assert cinemas[0] == Theatre(code="PVOO", name="PVR: Orion Mall, Dr Rajkumar Road")


@pytest.mark.parametrize(
    "bad",
    [
        {},
        None,
        [],
        {"venues": "x"},
        {"venues": [{"VenueCode": "bad code", "VenueName": "X"}, {"VenueCode": "ABCD"}]},
        {"venues": [], "error": {"message": "Something went wrong"}},
    ],
)
def test_parse_cinemas_bad_shape_raises(bad):
    with pytest.raises(ProviderError):
        bms.parse_cinemas(bad)


def test_parse_cinemas_empty_list_is_empty():
    assert bms.parse_cinemas({"venues": [], "error": {}}) == []


def names(theatres) -> list[str]:
    return [t.name for t in theatres]


def test_match_theatres_orion(cinemas):
    found = bms.match_theatres(cinemas, "orion")
    assert found[0].code == "PVOO"
    assert names(found) == [
        "PVR: Orion Mall, Dr Rajkumar Road",
        "PVR: Orion Uptown, Old Madras Road, Bengaluru",
        "Cinepolis: Orion Avenue Mall, Banaswadi",
    ]


def test_match_theatres_tokens_any_order(cinemas):
    found = bms.match_theatres(cinemas, "PVR forum")
    assert {t.code for t in found} == {"PSPR", "PVFF", "PDWR"}
    assert bms.match_theatres(cinemas, "forum pvr") == found
    assert bms.match_theatres(cinemas, "koramangala forum")[0].code == "PVFF"


def test_match_theatres_ranking(cinemas):
    pool = [
        Theatre("AAAA", "Big Cinemas: Orion Road"),  # word match
        Theatre("BBBB", "Orion Talkies: Hebbal"),  # prefix
        Theatre("CCCC", "Orion"),  # exact
        Theatre("DDDD", "Theatre near Orionmall"),  # word-start only
        Theatre("EEEE", "Lorion Cinema"),  # substring only: ranked last
        Theatre("FFFF", "Forum Cinemas"),  # no match
    ]
    assert [t.code for t in bms.match_theatres(pool, "ORION")] == ["CCCC", "BBBB", "AAAA", "DDDD", "EEEE"]
    assert [t.code for t in bms.match_theatres(cinemas, "pvoo")] == ["PVOO"]  # venue code
    assert names(bms.match_theatres(cinemas, "inox: galleria")) == ["INOX: Galleria Mall, Yelahanka"]
    assert bms.match_theatres(cinemas, "zzzz") == []
    assert bms.match_theatres(cinemas, "  ") == []
    assert len(bms.match_theatres(cinemas, "pvr")) == 10


async def test_search_theatres_caches_city_list(provider, monkeypatch):
    calls = []

    async def fake_api_get(url, city, *, what, params=None, extra_headers=None):
        calls.append((url, params, extra_headers))
        return load("cinemas.json")

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    assert (await provider.search_theatres("orion", BANG))[0].code == "PVOO"
    assert (await provider.search_theatres("pvr forum", BANG))[0].code == "PSPR"
    assert await provider.search_theatres("", BANG) == []
    assert len(calls) == 1
    url, params, headers = calls[0]
    assert url == bms.CINEMAS_URL and params["regionCode"] == "BANG" and headers == {"x-event-type": "MT"}


async def test_search_theatres_errors_raise(provider, monkeypatch):
    async def fake_api_get(url, city, *, what, params=None, extra_headers=None):
        return {"unexpected": True}

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    with pytest.raises(ProviderError):
        await provider.search_theatres("orion", BANG)
    with pytest.raises(ProviderError):
        await provider.search_theatres("orion", City(code="BANG", name="B", slug="../x"))


# ---------------------------------------------------------------- shows: price bands, availability, times

from datetime import datetime, timezone  # noqa: E402

from moviebot.models import CityMovies, PriceBand  # noqa: E402

COIM = City(code="COIM", name="Coimbatore", slug="coimbatore")
MR_BHAARATH = Movie(
    id="ET00509728", title="Mr Bhaarath", url="https://in.bookmyshow.com/movies/coimbatore/mr-bhaarath/ET00509728"
)
COIM_STRIP = [f"202612{d}" for d in range(16, 21)]  # enabled dates; the 21st and 22nd are disabled
BUY = "https://in.bookmyshow.com/movies/coimbatore/mr-bhaarath/buytickets/ET00509728/"


def coim_venue(data: dict, code: str) -> dict:
    group = data["data"]["showtimeWidgets"][0]["data"][0]
    return next(v for v in group["data"] if v["id"] == code)


def coim_date(date_code: str) -> dict:
    """showtimes_coimbatore.json re-dated to `date_code`, with that date's own session ids."""
    data = copy.deepcopy(load("showtimes_coimbatore.json"))
    body = data["data"]
    body["additionalData"]["dateCode"] = date_code
    for item in body["topStickyWidgets"][0]["data"]:
        if "disabled" not in item["styleId"]:
            item["styleId"] = "date-selected" if item["id"] == date_code else "date-default"
    for group in body["showtimeWidgets"][0]["data"]:
        for venue in group["data"]:
            for section in venue["showtimesSections"]:
                for show in section["showtimes"]:
                    extra = show["additionalData"]
                    extra["showDateCode"] = date_code
                    extra["showDateTime"] = date_code + extra["showDateTime"][8:]
                    extra["cutOffDateTime"] = date_code + extra["cutOffDateTime"][8:]
                    if date_code != "20261216":
                        extra["sessionId"] += date_code[-2:]
    return data


class FakeCoimbatore:
    """Stands in for _api_get for Mr Bhaarath in Coimbatore; first date is the 16th."""

    def __init__(self, later=coim_date):
        self.dates: list[str] = []
        self.later = later

    async def __call__(self, url, city, *, what, params=None, extra_headers=None):
        assert url == bms.SHOWTIMES_URL and params["etCodes"] == MR_BHAARATH.id
        self.dates.append(params["dateCode"])
        if params["dateCode"] == "":
            return load("showtimes_coimbatore.json")
        result = self.later(params["dateCode"])
        if isinstance(result, Exception):
            raise result
        return result


def coim_page(data=None):
    data = data if data is not None else load("showtimes_coimbatore.json")
    return bms.parse_showtimes_page(data, MR_BHAARATH.id, lambda d: bms.booking_url(MR_BHAARATH, COIM, d))


def venue(status, code):
    return next(v for v in status.venues if v.theatre.code == code)


def test_price_chips_parsed():
    chips = bms.parse_price_chips(load("showtimes_coimbatore.json")["data"])
    assert chips == {
        "pf1": PriceBand(0, 100),
        "pf2": PriceBand(101, 200),
        "pf3": PriceBand(201, 300),
        "pf4": PriceBand(301, 400),
        "pf5": PriceBand(401, 500),
    }


def test_price_chip_titles():
    assert bms._parse_price_title("₹1,001 - ₹1,100") == PriceBand(1001, 1100)
    assert bms._parse_price_title("₹0 - ₹200") == PriceBand(0, 200)
    assert bms._parse_price_title("Above ₹1500") == PriceBand(1501, None)
    assert bms._parse_price_title("above ₹1,500") == PriceBand(1501, None)
    assert bms._parse_price_title("₹1500 & above") == PriceBand(1501, None)
    assert bms._parse_price_title("₹1500+") == PriceBand(1501, None)
    assert bms._parse_price_title("Clear filters") is None
    assert bms._parse_price_title("₹300 - ₹200") is None


def test_conflicting_price_chip_is_dropped():
    chip = {"type": "chip", "title": "₹0 - ₹200", "cta": {"additionalData": {"filterID": "pf1", "categoryId": "price"}}}
    body = load("showtimes_coimbatore.json")["data"]
    body["extra"] = [chip]
    chips = bms.parse_price_chips(body)
    assert "pf1" not in chips and chips["pf2"] == PriceBand(101, 200)


def test_shows_parsed_in_ist():
    status = bms.summarize_showtimes([coim_page()])
    srmj = venue(status, "SRMJ")
    assert srmj.theatre.name == "Miraj Cinemas: SRK Mall, Coimbatore"
    first = srmj.shows[0]
    assert first.start == "2026-12-16T18:50:00+05:30"
    assert datetime.fromisoformat(first.start).astimezone(timezone.utc).isoformat() == "2026-12-16T13:20:00+00:00"
    assert first.booking_closes == "2026-12-16T19:35:00+05:30"  # Miraj: 45 min after start
    assert first.session_id == "51457"
    assert first.screen == "4K Laser Atmos"
    assert first.available is True
    assert first.price_bands == (PriceBand(0, 100), PriceBand(101, 200))
    assert first.url == BUY + "20261216"
    assert [s.start[11:16] for s in srmj.shows] == ["18:50", "22:05"]
    bwcb = venue(status, "BWCB")
    assert len(bwcb.shows) == 6
    assert bwcb.shows[0].booking_closes == "2026-12-16T15:40:00+05:30"  # Broadway: 10 min after
    gold = [s for s in bwcb.shows if s.screen == "GOLD"]
    assert gold and all(s.price_bands == (PriceBand(401, 500),) for s in gold)


def test_show_unknown_price_id_skipped_and_no_bands():
    data = load("showtimes_coimbatore.json")
    shows = coim_venue(data, "SRMJ")["showtimesSections"][0]["showtimes"]
    shows[0]["filters"] = ["pf99", "pf3", "ag-3", "tf3", 7]
    shows[1]["filters"] = ["ag-3", "tf4"]
    srmj = venue(bms.summarize_showtimes([coim_page(data)]), "SRMJ")
    assert srmj.shows[0].price_bands == (PriceBand(201, 300),)
    assert srmj.shows[1].price_bands == ()


@pytest.mark.parametrize(("status", "available"), [("0", False), ("1", True), ("2", True), ("3", True), (3, True)])
def test_show_availability(status, available):
    raw = {"additionalData": {"showDateTime": "202612161850", "availStatus": status}}
    assert bms.parse_show(raw, {}).available is available


def test_unknown_availability_is_available_and_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(bms, "_warned_avail", set())
    data = load("showtimes_coimbatore.json")
    for show in coim_venue(data, "BWCB")["showtimesSections"][0]["showtimes"]:
        show["additionalData"]["availStatus"] = "9"
    del coim_venue(data, "SRMJ")["showtimesSections"][0]["showtimes"][0]["additionalData"]["availStatus"]
    with caplog.at_level("WARNING", logger=bms.log.name):
        status = bms.summarize_showtimes([coim_page(data)])
    assert all(s.available for s in venue(status, "BWCB").shows)
    assert venue(status, "SRMJ").shows[0].available is True
    warnings = [r for r in caplog.records if "availStatus" in r.getMessage()]
    assert len(warnings) == 2  # one for "9" (six shows), one for the missing value
    assert any("'9'" in r.getMessage() for r in warnings)
    assert any("'<missing>'" in r.getMessage() for r in warnings)


def test_show_without_start_is_skipped_but_venue_counts():
    data = load("showtimes_coimbatore.json")
    coim_venue(data, "SRMJ")["showtimesSections"][0]["showtimes"][0]["additionalData"]["showDateTime"] = "bad"
    status = bms.summarize_showtimes([coim_page(data)])
    assert [s.session_id for s in venue(status, "SRMJ").shows] == ["51458"]


def test_show_session_dedupe_in_page_and_across_dates():
    data = load("showtimes_coimbatore.json")
    section = coim_venue(data, "SRMJ")["showtimesSections"][0]
    section["showtimes"].append(copy.deepcopy(section["showtimes"][0]))
    later = coim_date("20261217")
    # The same session shows up again on the next date's page (e.g. a past-midnight show).
    coim_venue(later, "SRMJ")["showtimesSections"][0]["showtimes"].append(
        copy.deepcopy(load("showtimes_coimbatore.json")["data"]["showtimeWidgets"][0]["data"][0]["data"][0]
                      ["showtimesSections"][0]["showtimes"][1])
    )
    status = bms.summarize_showtimes([coim_page(data), coim_page(later)])
    srmj = venue(status, "SRMJ")
    assert [s.session_id for s in srmj.shows] == ["51457", "51458", "5145717", "5145817"]
    assert [s.start for s in srmj.shows] == sorted(s.start for s in srmj.shows)
    assert srmj.shows[2].url == BUY + "20261217"


def test_old_fixture_shows_without_sessions_are_kept():
    status = bms.parse_showtimes(load("showtimes_open.json"), AVENGERS.id)
    orion = venue(status, "PVOO")
    assert len(orion.shows) == 3 and all(s.session_id is None for s in orion.shows)
    assert orion.shows[0].start == "2026-12-17T06:31:00+05:30"
    assert orion.shows[0].url is None  # no url builder given
    assert all(v.shows for v in status.venues)


# ---------------------------------------------------------------- all_dates / dates


async def test_check_booking_all_dates_fetches_every_enabled_date(provider, monkeypatch):
    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(MR_BHAARATH, COIM, theatres=("SRMJ", "BWCB"))
    assert fake.dates == [""]  # both seen on the first date: stop early
    assert len(venue(status, "SRMJ").shows) == 2

    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(MR_BHAARATH, COIM, theatres=("SRMJ", "BWCB"), all_dates=True)
    assert fake.dates == ["", *COIM_STRIP[1:]]  # disabled dates skipped
    srmj = venue(status, "SRMJ")
    assert srmj.dates == tuple(f"2026-12-{d}" for d in range(16, 21))
    assert len(srmj.shows) == 10
    assert [s.start for s in srmj.shows] == sorted(s.start for s in srmj.shows)
    assert srmj.shows[-1].url == BUY + "20261220"
    assert len(venue(status, "BWCB").shows) == 30
    assert status.url == BUY + "20261216"


async def test_check_booking_all_dates_respects_cap(provider, monkeypatch, caplog):
    monkeypatch.setattr(bms, "MAX_SHOWTIME_DATES", 3)
    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    await provider.check_booking(MR_BHAARATH, COIM, theatres=["SRMJ"], all_dates=True)
    assert fake.dates == ["", "20261217", "20261218"]
    assert "stopped after 3 dates" in caplog.text


async def test_check_booking_all_dates_without_theatres_one_request(provider, monkeypatch):
    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(MR_BHAARATH, COIM, all_dates=True)
    assert fake.dates == [""]
    assert venue(status, "SRMJ").shows  # shows are filled in without theatres too


async def test_check_booking_dates_without_theatres(provider, monkeypatch):
    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(MR_BHAARATH, COIM, dates=("2026-12-16", "2026-12-17"))
    assert fake.dates == ["", "20261217"]  # the 16th is the first response: not fetched again
    assert [s.start[:10] for s in venue(status, "SRMJ").shows] == ["2026-12-16"] * 2 + ["2026-12-17"] * 2


async def test_check_booking_dates_fetched_even_when_theatres_seen(provider, monkeypatch):
    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    await provider.check_booking(
        MR_BHAARATH, COIM, theatres=["SRMJ"], dates=["2026-12-18", "2026-12-21", "2026-12-25", "2026-12-18", "junk"]
    )
    assert fake.dates == ["", "20261218"]  # 21st is disabled, 25th not offered, junk ignored


async def test_check_booking_dates_then_walk_for_missing_theatre(provider, monkeypatch):
    fake = FakeCoimbatore()
    monkeypatch.setattr(provider, "_api_get", fake)
    await provider.check_booking(MR_BHAARATH, COIM, theatres=["ZZZZ"], dates=["2026-12-19"])
    assert fake.dates == ["", "20261219", "20261217", "20261218", "20261220"]  # each date once


async def test_check_booking_dates_failure_raises(provider, monkeypatch):
    def later(date_code):
        return ProviderError("showtimes: HTTP 503") if date_code == "20261217" else coim_date(date_code)

    monkeypatch.setattr(provider, "_api_get", FakeCoimbatore(later))
    with pytest.raises(ProviderError, match="2026-12-17"):
        await provider.check_booking(MR_BHAARATH, COIM, dates=["2026-12-17"])
    monkeypatch.setattr(provider, "_api_get", FakeCoimbatore(lambda d: coim_date("20261216")))
    with pytest.raises(ProviderError, match="asked for 2026-12-17"):  # site answered another date
        await provider.check_booking(MR_BHAARATH, COIM, dates=["2026-12-17"])


async def test_check_booking_dates_not_open_one_request(provider, monkeypatch):
    fake = FakeShowtimes(first=load("showtimes_not_open.json"))
    monkeypatch.setattr(provider, "_api_get", fake)
    status = await provider.check_booking(AVENGERS, BANG, theatres=["PVOO"], all_dates=True, dates=["2026-12-18"])
    assert status.open is False and fake.dates == [""]


# ---------------------------------------------------------------- list_theatres / list_movies


async def test_list_theatres_sorted_and_cached(provider, monkeypatch):
    calls = []

    async def fake_api_get(url, city, *, what, params=None, extra_headers=None):
        calls.append(url)
        data = load("cinemas.json")
        data["venues"].append({"VenueCode": "ZZLC", "VenueName": "aaa lowercase cinema"})
        return data

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    theatres = await provider.list_theatres(BANG)
    assert len(theatres) == 27
    assert theatres[0] == Theatre("ZZLC", "aaa lowercase cinema")  # case-insensitive
    assert [t.name.casefold() for t in theatres] == sorted(t.name.casefold() for t in theatres)
    assert (await provider.search_theatres("orion", BANG))[0].code == "PVOO"
    assert calls == [bms.CINEMAS_URL]


async def test_list_theatres_errors_raise(provider, monkeypatch):
    async def fake_api_get(url, city, *, what, params=None, extra_headers=None):
        return {"unexpected": True}

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    with pytest.raises(ProviderError):
        await provider.list_theatres(BANG)
    with pytest.raises(ProviderError):
        await provider.list_theatres(City(code="BANG", name="B", slug="../x"))


async def test_list_movies_split_and_deduped(provider, monkeypatch):
    calls = []
    now = load("now_showing.json")
    upcoming = load("upcoming.json")
    # Upcoming repeats a now-showing title and one of its own cards.
    upcoming["listings"][1]["cards"] += [now["listings"][1]["cards"][0], upcoming["listings"][1]["cards"][0]]

    async def fake_api_get(url, city, *, what, params=None, extra_headers=None):
        calls.append(url)
        if url.endswith("/upcoming-movies-bengaluru"):
            return upcoming
        if url.endswith("/movies-bengaluru"):
            return now
        if url == bms.SEARCH_URL:
            return load("search_maze.json")
        raise AssertionError(url)

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    movies = await provider.list_movies(BANG)
    assert isinstance(movies, CityMovies)
    assert [m.id for m in movies.now_showing] == [m.id for m in bms.parse_listing(now)]
    assert [m.id for m in movies.upcoming] == [m.id for m in bms.parse_listing(load("upcoming.json"))]
    assert AVENGERS.id in {m.id for m in movies.now_showing}
    assert not {m.id for m in movies.now_showing} & {m.id for m in movies.upcoming}
    assert movies.upcoming[0].id == THE_MAZE.id
    # search_movies shares the listing cache.
    assert [m.id for m in await provider.search_movies("maze", BANG)] == [THE_MAZE.id]
    assert sum(1 for u in calls if u != bms.SEARCH_URL) == 2


async def test_list_movies_failure_raises(provider, monkeypatch):
    async def fake_api_get(url, city, *, what, params=None, extra_headers=None):
        if "upcoming" in url:
            raise ProviderError("upcoming listing: HTTP 503")
        return load("now_showing.json")

    monkeypatch.setattr(provider, "_api_get", fake_api_get)
    with pytest.raises(ProviderError):
        await provider.list_movies(BANG)


# ---------------------------------------------------------------- city list fallback (Cloudflare)

from moviebot.providers.base import ProviderBlocked  # noqa: E402

BLOCKED = "regions: blocked by Cloudflare challenge (HTTP 403)"


def _regions_blocked(provider, monkeypatch, calls=None):
    async def fake_get_json(url, *, what, params=None, headers=None):
        if calls is not None:
            calls.append(url)
        raise ProviderBlocked(BLOCKED)

    monkeypatch.setattr(provider, "_get_json", fake_get_json)


def _regions_live(provider, monkeypatch, data, calls=None):
    async def fake_get_json(url, *, what, params=None, headers=None):
        if calls is not None:
            calls.append(url)
        assert url == bms.REGIONS_URL
        return data

    monkeypatch.setattr(provider, "_get_json", fake_get_json)


def test_cloudflare_page_raises_provider_blocked():
    html = (FIXTURES / "cloudflare_challenge.html").read_text(encoding="utf-8")
    with pytest.raises(ProviderBlocked):
        bms.parse_json_response(403, html, what="regions")
    assert issubclass(ProviderBlocked, ProviderError)  # existing handlers still catch it


def test_bundled_city_list_parses():
    codes = {r.city.code for r in bms.read_regions(bms.BUNDLED_CITIES_PATH)}
    assert {"CHEN", "COIM", "BANG", "MUMBAI", "NCR"} <= codes


async def test_find_city_uses_bundled_list_when_blocked(monkeypatch, caplog):
    provider = bms.BookMyShowProvider()
    calls: list[str] = []
    _regions_blocked(provider, monkeypatch, calls)
    assert await provider.find_city("chennai") == [City("CHEN", "Chennai", "chennai")]
    assert (await provider.find_city("madras"))[0].code == "CHEN"
    assert (await provider.find_city("coimbatore"))[0].code == "COIM"
    assert "using a saved list" in caplog.text
    assert calls == [bms.REGIONS_URL]  # no retry until REGIONS_RETRY_SECONDS have passed


async def test_find_city_not_in_saved_list_still_reports_block(monkeypatch):
    provider = bms.BookMyShowProvider()
    _regions_blocked(provider, monkeypatch)
    with pytest.raises(ProviderBlocked, match="saved city list"):
        await provider.find_city("udalguri")  # real city, but not in the bundled list


async def test_live_city_list_is_snapshotted_and_used_later(monkeypatch, tmp_path):
    snapshot = tmp_path / "data" / bms.REGIONS_SNAPSHOT_NAME
    first = bms.BookMyShowProvider(regions_snapshot=snapshot)
    _regions_live(first, monkeypatch, load("regions.json"))
    assert (await first.find_city("udalguri"))[0].code in ("UDG", "UDGZ")
    assert snapshot.exists()

    # A later run on a blocked server falls back to the snapshot, so cities beyond the
    # bundled list still resolve.
    second = bms.BookMyShowProvider(regions_snapshot=snapshot)
    _regions_blocked(second, monkeypatch)
    assert (await second.find_city("udalguri"))[0].code in ("UDG", "UDGZ")
    assert (await second.find_city("coimbatore"))[0].code == "COIM"  # bundled still merged in


async def test_blocked_city_list_retries_live_after_an_hour(monkeypatch):
    provider = bms.BookMyShowProvider()
    calls: list[str] = []
    _regions_blocked(provider, monkeypatch, calls)
    await provider.find_city("chennai")
    await provider.find_city("chennai")
    assert len(calls) == 1

    provider._regions_retry_at = 0.0  # pretend the hour has passed
    _regions_live(provider, monkeypatch, load("regions.json"), calls)
    assert (await provider.find_city("udalguri"))[0].code in ("UDG", "UDGZ")
    assert len(calls) == 2 and provider._regions_live
    await provider.find_city("chennai")
    assert len(calls) == 2  # live list is cached for good


async def test_unreadable_snapshot_is_ignored(monkeypatch, tmp_path, caplog):
    snapshot = tmp_path / bms.REGIONS_SNAPSHOT_NAME
    snapshot.write_text("{not json", encoding="utf-8")
    provider = bms.BookMyShowProvider(regions_snapshot=snapshot)
    _regions_blocked(provider, monkeypatch)
    assert (await provider.find_city("chennai"))[0].code == "CHEN"
    assert "unreadable" in caplog.text


def test_write_regions_round_trip(tmp_path):
    regions = bms.parse_regions(load("regions.json"))
    path = tmp_path / "x" / "cities.json"
    bms.write_regions(path, regions)
    assert [r.city for r in bms.read_regions(path)] == [r.city for r in regions]
    assert [p.name for p in path.parent.iterdir()] == ["cities.json"]  # no temp files left
