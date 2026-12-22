"""BookMyShow provider.

BookMyShow has no public API, so this uses the JSON endpoints its own website calls.
Everything goes over plain HTTPS with curl_cffi impersonating Chrome's TLS fingerprint,
which is enough to get past Cloudflare (plain curl gets a "Just a moment..." challenge).

Endpoints (all GET, read-only):
- Regions:   /api/explore/v1/discover/regions                  (no extra headers)
- Listings:  /api/explore/v1/discover/movies-<slug>            (now showing)
             /api/explore/v1/discover/upcoming-movies-<slug>   (coming soon)
- Search:    /api/v1/search/dynamic?q=<query>
- Showtimes: /api/movies-data/v5/showtimes-by-event/primary-dynamic?etCodes=<code>&regionCode=<code>
             &dateCode=<YYYYMMDD or empty>...  One date per response; empty = first date with shows.
             The other bookable dates come from the response's date strip.
- Cinemas:   /api/movies-data/nearby-cinemas?cinemaListCall=false&regionCode=<code>&isFromCinemas=true
             &eventType=MT  (+ x-event-type: MT). Every movie venue in the region, the same data
             the /<slug>/cinemas page embeds.

Each showtime carries `additionalData` (sessionId, availStatus, showDateTime and
cutOffDateTime as YYYYMMDDHHMM in IST, showDateCode), `screenAttr` and `filters`. The pf*
filter ids are price ranges, defined per response by price chips in the filter sheet
({"type": "chip", "title": "₹101 - ₹200", "cta": {"additionalData": {"filterID": "pf2",
"categoryId": "price"}}}). The same pf id can mean different ranges in different responses
(pf2 is ₹101-200 in one city and ₹0-200 in another), so ids are mapped per response.
availStatus follows the site's showtimes legend (categoriesMap in its JS bundle):
0 Sold Out (grey pill), 1 Almost Full, 2 Filling Fast (orange), 3 Available (green).

Listings, search and showtimes need the `x-bms-id` header (an anonymous visitor id that
the site sets as the `bmsId` cookie on any normal page load) plus `x-platform-code:
DESKTOP-WEB`; without the latter the listing comes back as an empty "no movies" layout.

Parsing lives in small pure functions so tests can feed saved responses directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from curl_cffi.curl import CurlError
from curl_cffi.requests import AsyncSession

from moviebot.models import (
    AVAILABILITY_ALMOST_FULL,
    AVAILABILITY_AVAILABLE,
    AVAILABILITY_FILLING_FAST,
    AVAILABILITY_SOLD_OUT,
    BookingStatus,
    City,
    CityMovies,
    Movie,
    PriceBand,
    Show,
    Theatre,
    VenueShows,
)
from moviebot.providers.base import Provider, ProviderBlocked, ProviderError

log = logging.getLogger(__name__)

BASE = "https://in.bookmyshow.com"
REGIONS_URL = BASE + "/api/explore/v1/discover/regions"
# City list shipped with the bot, used when the live list can't be fetched (e.g. Cloudflare
# blocks the server). Refresh it with `uv run python -m moviebot.update_cities`.
BUNDLED_CITIES_PATH = Path(__file__).with_name("bookmyshow_cities.json")
REGIONS_SNAPSHOT_NAME = "bookmyshow_regions.json"  # last good live list, in the data dir
REGIONS_RETRY_SECONDS = 3600.0  # while on a saved list, try the live list again this often
LISTING_URL = BASE + "/api/explore/v1/discover/{kind}-{slug}"  # kind: movies | upcoming-movies
SEARCH_URL = BASE + "/api/v1/search/dynamic"
SHOWTIMES_URL = BASE + "/api/movies-data/v5/showtimes-by-event/primary-dynamic"
CINEMAS_URL = BASE + "/api/movies-data/nearby-cinemas"
VISITOR_PAGE_URL = BASE + "/explore/movies-{slug}"  # any page that sets the bmsId cookie

# metadata.error.errorCode the showtimes endpoint returns when an event has no shows in the region.
NO_SHOWS_ERROR_CODE = "1a.1b.2001"
SEARCH_MIN_QUERY_LEN = 3  # the site's own queryMinLengthForApi
# Most showtimes requests one check_booking may make (first date included). The date strip
# normally offers about a week, so this is only hit if the site starts listing more days.
MAX_SHOWTIME_DATES = 10
THEATRE_SEARCH_LIMIT = 10

EVENT_CODE_RE = re.compile(r"^ET\d{8}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
REGION_CODE_RE = re.compile(r"^[A-Z0-9]{2,12}$")
BMS_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DATE_CODE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
DATETIME_CODE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})$")
ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
VENUE_CODE_RE = re.compile(r"^[A-Z0-9]{2,16}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
PRICE_RANGE_RE = re.compile(r"^\s*₹\s*([\d,]+)\s*[-–]\s*₹\s*([\d,]+)\s*$")
# "Above ₹1500", "₹1500 & above", "₹1500+": open-ended top band.
PRICE_ABOVE_RE = re.compile(
    r"^\s*(?:above\s*₹\s*([\d,]+)|₹\s*([\d,]+)\s*(?:&|and)?\s*(?:above|\+))\s*$", re.IGNORECASE
)

# showDateTime / cutOffDateTime are Indian local time. IST has been a fixed +05:30 since
# 1945 (no DST), so a fixed offset avoids depending on the system tz database.
IST = timezone(timedelta(hours=5, minutes=30), "IST")
# availStatus -> bookable. From the site's showtimes legend: 0 Sold Out, 1 Almost Full,
# 2 Filling Fast, 3 Available. Any other value counts as bookable (and is logged once),
# so a new code can't suppress an alert.
AVAIL_STATUS = {"0": False, "1": True, "2": True, "3": True}
# The same legend, kept at full granularity for the "filling fast" hint in alerts. Only
# `available` above gates an alert; this is presentation only, so an unknown code maps to
# None (no hint) rather than guessing.
AVAIL_DETAIL = {
    "0": AVAILABILITY_SOLD_OUT,
    "1": AVAILABILITY_ALMOST_FULL,
    "2": AVAILABILITY_FILLING_FAST,
    "3": AVAILABILITY_AVAILABLE,
}
_warned_avail: set[str] = set()

# Old/common names -> the name BookMyShow uses. The regions data already carries some
# aliases (bombay, madras, cochin, "gurugram (gurgaon)"), but not e.g. "bangalore".
CITY_ALIASES = {
    "bangalore": "bengaluru",
    "bengalooru": "bengaluru",
    "bombay": "mumbai",
    "gurgaon": "gurugram",
    "new delhi": "delhi",
    "madras": "chennai",
    "calcutta": "kolkata",
    "cochin": "kochi",
    "trivandrum": "thiruvananthapuram",
    "mysore": "mysuru",
    "mangalore": "mangaluru",
    "hubli": "hubballi",
    "belgaum": "belagavi",
    "poona": "pune",
    "baroda": "vadodara",
    "vizag": "visakhapatnam",
    "pondicherry": "puducherry",
}


@dataclass(frozen=True)
class Region:
    city: City
    aliases: tuple[str, ...]  # normalized alias strings from the regions data


# --------------------------------------------------------------------------- helpers


def _d(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _l(value: Any) -> list:
    return value if isinstance(value, list) else []


def _norm(text: str) -> str:
    """Lowercase, punctuation to spaces, collapse whitespace."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def _iso_date(date_code: Any) -> str | None:
    m = DATE_CODE_RE.match(str(date_code or ""))
    return f"{m[1]}-{m[2]}-{m[3]}" if m else None


def _safe_url(url: Any) -> str | None:
    """Only keep https links on the BookMyShow site."""
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    return url if parts.scheme == "https" and parts.netloc == "in.bookmyshow.com" else None


def _movie_slug(url: str | None, event_code: str) -> str | None:
    """'avengers-doomsday' from .../movies/[city/]avengers-doomsday/ET00439706."""
    if not url:
        return None
    segments = [s for s in urlsplit(url).path.split("/") if s]
    if event_code in segments:
        i = segments.index(event_code)
        if i >= 1 and SLUG_RE.match(segments[i - 1]):
            return segments[i - 1]
    return None


def booking_url(movie: Movie, city: City, date_code: str | None = None) -> str:
    """Where to send the user: the buytickets page if we can build it, else the movie page."""
    name = _movie_slug(movie.url, movie.id)
    if name and date_code:
        return f"{BASE}/movies/{city.slug}/{name}/buytickets/{movie.id}/{date_code}"
    if name:
        return f"{BASE}/movies/{city.slug}/{name}/{movie.id}"
    return movie.url or f"{BASE}/explore/movies-{city.slug}"


def is_cloudflare_challenge(text: str, cf_mitigated: str | None = None) -> bool:
    if (cf_mitigated or "").lower() == "challenge":
        return True
    head = text[:5000].lower()
    return (
        "<title>just a moment" in head
        or "challenges.cloudflare.com" in head
        or "cf-chl" in head
        or ("attention required" in head and "cloudflare" in head)
    )


_NOT_JSON = object()


def parse_json_response(
    status: int,
    text: str,
    *,
    content_type: str = "",
    cf_mitigated: str | None = None,
    what: str = "response",
) -> Any:
    """Decode a JSON API response or raise ProviderError saying why we can't."""
    if is_cloudflare_challenge(text, cf_mitigated):
        raise ProviderBlocked(f"{what}: blocked by Cloudflare challenge (HTTP {status})")
    try:
        data = json.loads(text)
    except ValueError:
        data = _NOT_JSON
    if status != 200:
        msg = data.get("message") if isinstance(data, dict) else None
        raise ProviderError(f"{what}: HTTP {status}" + (f" ({str(msg)[:100]})" if msg else ""))
    if data is _NOT_JSON:
        raise ProviderError(f"{what}: non-JSON response ({content_type[:40] or 'no content-type'})")
    return data


# --------------------------------------------------------------------------- regions


def parse_regions(data: Any) -> list[Region]:
    """Regions endpoint -> Region list, top cities first, deduped by region code."""
    root = _d(data).get("BookMyShow")
    if not isinstance(root, dict):
        raise ProviderError("regions: unexpected shape")
    out: list[Region] = []
    seen: set[str] = set()
    for key in ("TopCities", "OtherCities"):
        items = root.get(key, [])
        if not isinstance(items, list):
            raise ProviderError(f"regions: {key} is not a list")
        for item in items:
            item = _d(item)
            code, name, slug = (str(item.get(k) or "").strip() for k in ("RegionCode", "RegionName", "RegionSlug"))
            if not (REGION_CODE_RE.match(code) and name and SLUG_RE.match(slug)) or code in seen:
                continue
            seen.add(code)
            aliases = tuple(a for a in (_norm(x) for x in _l(item.get("Alias")) if isinstance(x, str)) if a)
            out.append(Region(City(code=code, name=name, slug=slug), aliases))
    if not out:
        raise ProviderError("regions: no cities in response")
    return out


def regions_to_data(regions: Iterable[Region]) -> dict:
    """Region list -> the regions endpoint's shape (only the fields parse_regions reads)."""
    return {
        "BookMyShow": {
            "TopCities": [],
            "OtherCities": [
                {
                    "RegionCode": r.city.code,
                    "RegionName": r.city.name,
                    "RegionSlug": r.city.slug,
                    "Alias": list(r.aliases),
                }
                for r in regions
            ],
        }
    }


def write_regions(path: Path, regions: Iterable[Region]) -> None:
    """Save a city list atomically (a crash mid-write can't leave a half-written file)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(regions_to_data(regions), f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_regions(path: Path) -> list[Region]:
    """A saved city list, or [] if it's missing or unreadable (logged)."""
    try:
        return parse_regions(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, ProviderError) as e:
        log.warning("Ignoring unreadable BookMyShow city list %s: %s", path, e)
        return []


def _score_city(region: Region, q: str, raw_code: str) -> int | None:
    name, slug = _norm(region.city.name), _norm(region.city.slug)
    if region.city.code == raw_code or q in (name, slug):
        return 0
    if q in region.aliases:
        return 1
    if name.startswith(q) or slug.startswith(q):
        return 2
    if any(a.startswith(q) or q in a.split() for a in region.aliases):
        return 3
    if q in name or q in slug:
        return 4
    if any(q in a for a in region.aliases):
        return 5
    return None


def match_cities(regions: list[Region], query: str, limit: int = 10) -> list[City]:
    """Cities matching `query` on name/slug/code/aliases, best first (ties keep site order)."""
    q = _norm(query)
    if not q:
        return []
    candidates = {q, CITY_ALIASES.get(q, q)}
    raw_code = query.strip().upper()
    scored: list[tuple[int, int, City]] = []
    for idx, region in enumerate(regions):
        scores = [s for c in candidates if (s := _score_city(region, c, raw_code)) is not None]
        if scores:
            scored.append((min(scores), idx, region.city))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [city for _, _, city in scored[:limit]]


# --------------------------------------------------------------------------- movies


def _card_lines(card: dict) -> list[str]:
    lines = []
    for block in _l(card.get("text")):
        parts = [str(c.get("text") or "") for c in _l(_d(block).get("components")) if isinstance(c, dict)]
        lines.append(" ".join(p.strip() for p in parts if p.strip()))
    return lines


def _movie_from_card(card: Any) -> Movie | None:
    card = _d(card)
    analytics = _d(card.get("analytics"))
    code = str(analytics.get("event_code") or "")
    if not EVENT_CODE_RE.match(code):
        return None
    lines = _card_lines(card)
    title = str(analytics.get("title") or (lines[0] if lines else "") or card.get("seoText") or "").strip()
    if not title:
        return None
    language = None
    primary = str(analytics.get("language") or "").strip()
    if primary:
        language = primary.title()
        # Now-showing cards carry a "English, Hindi, Tamil" line; prefer it when present.
        for line in lines[1:]:
            if primary.lower() in [t.strip().lower() for t in line.split(",")]:
                language = line
                break
    return Movie(id=code, title=title, url=_safe_url(card.get("ctaUrl")), language=language)


def parse_listing(data: Any) -> list[Movie]:
    """A movies-<slug> / upcoming-movies-<slug> response -> movies in page order."""
    listings = _d(data).get("listings")
    if not isinstance(listings, list):
        raise ProviderError("listing: unexpected shape")
    movies: list[Movie] = []
    seen: set[str] = set()
    for widget in listings:
        for card in _l(_d(widget).get("cards")):
            movie = _movie_from_card(card)
            if movie and movie.id not in seen:
                seen.add(movie.id)
                movies.append(movie)
    return movies


def parse_search(data: Any, city_slug: str) -> list[Movie]:
    """Search response -> theatrical movies (drops people, events, plays, streaming-only titles)."""
    body = _d(data).get("data")
    if not isinstance(body, dict):
        raise ProviderError("search: unexpected shape")
    movies: list[Movie] = []
    for widget in _d(body.get("widgets")).values():
        for card in _l(_d(_d(_d(widget).get("data")).get("cards")).get("data")):
            item = _d(_d(card).get("data"))
            cta = _d(item.get("cta"))
            kind = _d(cta.get("analytics")).get("type") or _d(item.get("analytics")).get("type")
            code = str(item.get("identifier") or "")
            title = str(item.get("result-title") or "").strip()
            context = str(item.get("result-context") or "").strip().lower()
            if kind != "movies" or not EVENT_CODE_RE.match(code) or not title or context.startswith("in streaming"):
                continue
            url = _safe_url(cta.get("url"))
            name = _movie_slug(url, code)
            if name:  # search links have no city; point at the city page like listings do
                url = f"{BASE}/movies/{city_slug}/{name}/{code}"
            language = item.get("result-language")
            movies.append(
                Movie(id=code, title=title, url=url, language=str(language).strip() if language else None)
            )
    return movies


def _dedupe(movies: list[Movie]) -> list[Movie]:
    seen: set[str] = set()
    out = []
    for m in movies:
        if m.id not in seen:
            seen.add(m.id)
            out.append(m)
    return out


def rank_movies(query: str, movies: list[Movie], limit: int = 10) -> list[Movie]:
    """Case-insensitive title match, best first; ties keep input order."""
    q = _norm(query)
    if not q:
        return []
    q_tokens = q.split()
    scored: list[tuple[int, int, Movie]] = []
    for idx, movie in enumerate(_dedupe(movies)):
        title = _norm(movie.title)
        words = title.split()
        if title == q:
            score = 0
        elif title.startswith(q):
            score = 1
        elif re.search(rf"\b{re.escape(q)}\b", title):
            score = 2
        elif q in title:
            score = 3
        elif all(any(w.startswith(t) for w in words) for t in q_tokens):
            score = 4
        else:
            continue
        scored.append((score, idx, movie))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [m for _, _, m in scored[:limit]]


# --------------------------------------------------------------------------- showtimes


def _ist_iso(code: Any) -> str | None:
    """'202612161850' (IST wall time) -> '2026-12-16T18:50:00+05:30'."""
    m = DATETIME_CODE_RE.match(str(code or ""))
    if not m:
        return None
    try:
        return datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), tzinfo=IST).isoformat()
    except ValueError:
        return None


def _date_code(iso: Any) -> str | None:
    """'2026-12-16' -> '20261216'."""
    m = ISO_DATE_RE.match(str(iso or "").strip())
    return f"{m[1]}{m[2]}{m[3]}" if m else None


def _parse_price_title(title: Any) -> PriceBand | None:
    """'₹101 - ₹200' -> PriceBand(101, 200); 'Above ₹1500' -> PriceBand(1501, None).
    Anything else -> None."""
    text = str(title or "")
    if above := PRICE_ABOVE_RE.match(text):
        amount = above[1] or above[2]
        return PriceBand(int(amount.replace(",", "")) + 1, None)
    m = PRICE_RANGE_RE.match(text)
    if not m:
        return None
    low, high = int(m[1].replace(",", "")), int(m[2].replace(",", ""))
    return PriceBand(low, high) if low <= high else None


def parse_price_chips(body: Any) -> dict[str, PriceBand]:
    """pf* filter id -> PriceBand, from the price chips anywhere in one showtimes response.

    The ids are only meaningful within the response that defines them. An id given two
    different ranges in the same response is dropped (unknown) rather than guessed.
    """
    found: dict[str, PriceBand | None] = {}
    stack: list[tuple[Any, int]] = [(body, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > 20:
            continue
        if isinstance(node, list):
            stack.extend((v, depth + 1) for v in node)
            continue
        if not isinstance(node, dict):
            continue
        if node.get("type") == "chip":
            extra = _d(_d(node.get("cta")).get("additionalData"))
            fid = extra.get("filterID")
            if extra.get("categoryId") == "price" and isinstance(fid, str) and fid:
                band = _parse_price_title(node.get("title"))
                if band is not None:
                    if fid in found and found[fid] != band:
                        found[fid] = None  # conflicting definitions
                    else:
                        found.setdefault(fid, band)
        stack.extend((v, depth + 1) for v in node.values() if isinstance(v, (dict, list)))
    return {fid: band for fid, band in found.items() if band is not None}


def _avail_key(status: Any) -> str:
    return str(status).strip()[:20] if status is not None else "<missing>"


def _available(status: Any) -> bool:
    """availStatus -> not sold out. Unknown values count as available, logged once each."""
    key = _avail_key(status)
    if key in AVAIL_STATUS:
        return AVAIL_STATUS[key]
    if key not in _warned_avail:
        _warned_avail.add(key)
        log.warning("BookMyShow: unknown showtime availStatus %r, treating it as available", key)
    return True


def _availability(status: Any) -> str | None:
    """availStatus -> one of the AVAILABILITY_* values, or None when the site didn't say or
    sent a code this doesn't know. Presentation only: `available` gates the alert."""
    return AVAIL_DETAIL.get(_avail_key(status))


def parse_show(
    raw: Any,
    prices: dict[str, PriceBand],
    url_for_date: Callable[[str], str] | None = None,
    page_date_code: str | None = None,
) -> Show | None:
    """One showtime dict -> Show, or None if it has no usable start time."""
    raw = _d(raw)
    extra = _d(raw.get("additionalData"))
    start = _ist_iso(extra.get("showDateTime"))
    if start is None:
        return None
    # The date the site lists the show under (a 00:30 show can belong to the previous day).
    date_code = str(extra.get("showDateCode") or "")
    if not DATE_CODE_RE.match(date_code):
        date_code = page_date_code or start[:10].replace("-", "")
    bands: list[PriceBand] = []
    for fid in _l(raw.get("filters")):
        band = prices.get(fid) if isinstance(fid, str) else None
        if band is not None and band not in bands:
            bands.append(band)
    bands.sort(key=lambda b: (b.low, b.high if b.high is not None else float("inf")))
    session = str(extra.get("sessionId") or "").strip()
    screen = " ".join(str(raw.get("screenAttr") or "").split())[:80]
    return Show(
        start=start,
        available=_available(extra.get("availStatus")),
        price_bands=tuple(bands),
        session_id=session if SESSION_ID_RE.match(session) else None,
        screen=screen or None,
        booking_closes=_ist_iso(extra.get("cutOffDateTime")),
        url=url_for_date(date_code) if url_for_date else None,
        availability=_availability(extra.get("availStatus")),
    )


def _show_sort_key(show: Show) -> tuple[datetime, str]:
    return datetime.fromisoformat(show.start), show.session_id or ""


def _merge_shows(into: list[Show], shows: Iterable[Show], seen: set[str]) -> None:
    """Append shows, skipping session ids already in `seen` (shows without an id are kept)."""
    for show in shows:
        if show.session_id is not None:
            if show.session_id in seen:
                continue
            seen.add(show.session_id)
        into.append(show)


@dataclass
class ShowtimesPage:
    """One showtimes response, i.e. one date, parsed."""

    date_code: str | None  # YYYYMMDD the response is for, if it says
    no_shows: bool = False  # the site explicitly said there are no shows in the region
    show_count: int = 0
    show_dates: set[str] = field(default_factory=set)  # ISO dates seen on showtimes
    # Venues with at least one showtime: key -> (name, ISO dates). The key is the venue code,
    # or a "#..." placeholder (never a valid code) when the card has no usable code.
    venues: dict[str, tuple[str, set[str]]] = field(default_factory=dict)
    strip: list[str] = field(default_factory=list)  # enabled YYYYMMDD in the date strip, in order
    shows: dict[str, list[Show]] = field(default_factory=dict)  # venue key -> shows, deduped


def _date_strip(body: dict) -> tuple[list[str], str | None]:
    """Enabled date codes from the date strip (in order), plus the selected one."""
    enabled: list[str] = []
    selected = None
    for widget in _l(body.get("topStickyWidgets")):
        if _d(widget).get("type") != "horizontal-block-list":
            continue
        for item in _l(widget.get("data")):
            item = _d(item)
            code = str(item.get("id") or "")
            style = str(item.get("styleId", ""))
            if _d(item.get("cta")).get("type") != "dateSelector" or not DATE_CODE_RE.match(code):
                continue
            if "disable" not in style and code not in enabled:
                enabled.append(code)
            if "selected" in style:
                selected = code
    return enabled, selected


def parse_showtimes_page(
    data: Any, event_code: str, url_for_date: Callable[[str], str] | None = None
) -> ShowtimesPage:
    """Showtimes response -> ShowtimesPage. Raises unless it has shows or explicitly has none.

    `url_for_date(YYYYMMDD)` builds each Show's url; without it Show.url is None.
    """
    body = _d(data).get("data")
    if not isinstance(body, dict):
        raise ProviderError("showtimes: unexpected shape")
    extra = _d(body.get("additionalData"))
    reported = extra.get("eventCode")
    if reported and reported != event_code:
        raise ProviderError(f"showtimes: response is for {str(reported)[:20]}, not {event_code}")
    strip, selected = _date_strip(body)
    date_code = str(extra.get("dateCode") or "")
    page = ShowtimesPage(date_code=date_code if DATE_CODE_RE.match(date_code) else selected)
    prices = parse_price_chips(body)
    seen_sessions: dict[str, set[str]] = {}

    for widget in _l(body.get("showtimeWidgets")):
        if _d(widget).get("type") != "groupList":
            continue
        for group in _l(widget.get("data")):
            for venue in _l(_d(group).get("data")):
                venue = _d(venue)
                if venue.get("type") != "venue-card":
                    continue
                count = 0
                dates: set[str] = set()
                shows: list[Show] = []
                for section in _l(venue.get("showtimesSections")):
                    for show in _l(_d(section).get("showtimes")):
                        if isinstance(show, dict):
                            count += 1
                            if iso := _iso_date(_d(show.get("additionalData")).get("showDateCode")):
                                dates.add(iso)
                            if parsed := parse_show(show, prices, url_for_date, page.date_code):
                                shows.append(parsed)
                if not count:
                    continue
                if not dates and (page_iso := _iso_date(page.date_code)):
                    dates.add(page_iso)
                info = _d(venue.get("additionalData"))
                code = str(info.get("venueCode") or venue.get("id") or "").strip()
                key = code if VENUE_CODE_RE.match(code) else f"#{page.date_code}:{len(page.venues)}"
                name = str(info.get("venueName") or "").strip()[:200] or code or key
                page.venues.setdefault(key, (name, set()))[1].update(dates)
                _merge_shows(page.shows.setdefault(key, []), shows, seen_sessions.setdefault(key, set()))
                page.show_count += count
                page.show_dates |= dates

    if page.venues:
        page.strip = strip
        return page
    error = _d(_d(data).get("metadata")).get("error")
    if isinstance(error, dict):
        code = error.get("errorCode")
        if code == NO_SHOWS_ERROR_CODE:
            page.no_shows = True
            return page
        raise ProviderError(f"showtimes: site error {str(code)[:30]!r}: {str(error.get('message') or '')[:80]}")
    raise ProviderError("showtimes: no venues and no 'no shows' error in response")


def summarize_showtimes(pages: list[ShowtimesPage]) -> BookingStatus:
    """Merge one or more dates' pages (first date first) into a BookingStatus (url left empty).

    open=True only if the first page lists at least one showtime; open=False only when the
    site explicitly said there are no shows in the region.
    """
    if not pages:
        raise ProviderError("showtimes: nothing to summarize")
    if pages[0].no_shows:
        return BookingStatus(open=False, theatre_count=0, detail="no shows in this city yet")
    merged: dict[str, tuple[str, set[str]]] = {}
    merged_shows: dict[str, list[Show]] = {}
    seen_sessions: dict[str, set[str]] = {}
    dates: set[str] = set()
    shows = 0
    for page in pages:
        shows += page.show_count
        dates |= page.show_dates
        # The date strip lists the other days you can pick; include enabled ones.
        dates |= {iso for d in page.strip if (iso := _iso_date(d))}
        for key, (name, venue_dates) in page.venues.items():
            merged.setdefault(key, (name, set()))[1].update(venue_dates)
            _merge_shows(
                merged_shows.setdefault(key, []), page.shows.get(key, ()), seen_sessions.setdefault(key, set())
            )
    show_dates = tuple(sorted(dates))
    venues = tuple(
        VenueShows(
            Theatre(code=key, name=name),
            tuple(sorted(venue_dates)),
            tuple(sorted(merged_shows.get(key, ()), key=_show_sort_key)),
        )
        for key, (name, venue_dates) in merged.items()
        if VENUE_CODE_RE.match(key)
    )
    detail = f"{shows} shows at {len(merged)} venues"
    if len(pages) > 1:
        detail += f" across {len(pages)} dates checked"
    if show_dates:
        detail += f"; first date {show_dates[0]}"
    return BookingStatus(
        open=True, show_dates=show_dates, theatre_count=len(merged), detail=detail, venues=venues
    )


def parse_showtimes(data: Any, event_code: str) -> BookingStatus:
    """A single showtimes response -> BookingStatus (url left empty; the caller fills it in)."""
    return summarize_showtimes([parse_showtimes_page(data, event_code)])


# --------------------------------------------------------------------------- theatres


def parse_cinemas(data: Any) -> list[Theatre]:
    """nearby-cinemas response -> theatres in site order (popularity), deduped by code."""
    root = _d(data)
    venues = root.get("venues")
    if not isinstance(venues, list):
        raise ProviderError("cinemas: unexpected shape")
    error = root.get("error")
    if error:
        msg = error.get("message") or error.get("errorCode") if isinstance(error, dict) else error
        raise ProviderError(f"cinemas: site error {str(msg)[:100]!r}")
    out: list[Theatre] = []
    seen: set[str] = set()
    for venue in venues:
        venue = _d(venue)
        code = str(venue.get("VenueCode") or "").strip()
        name = str(venue.get("VenueName") or "").strip()[:200]
        if VENUE_CODE_RE.match(code) and name and code not in seen:
            seen.add(code)
            out.append(Theatre(code=code, name=name))
    if venues and not out:
        raise ProviderError("cinemas: no usable venues in response")
    return out


def match_theatres(theatres: Iterable[Theatre], query: str, limit: int = THEATRE_SEARCH_LIMIT) -> list[Theatre]:
    """Case-insensitive, token-based name match, best first; ties keep input (site) order.

    exact name or venue code > name prefix > phrase at a word start ("orion" in "PVR: Orion
    Mall") > every token starts a word, any order ("pvr forum") > every token is a substring.
    """
    q = _norm(query)
    if not q:
        return []
    tokens = q.split()
    raw_code = query.strip().upper()
    scored: list[tuple[int, int, Theatre]] = []
    for idx, theatre in enumerate(theatres):
        name = _norm(theatre.name)
        words = name.split()
        if theatre.code == raw_code or name == q:
            score = 0
        elif name.startswith(q):
            score = 1
        elif re.search(rf"\b{re.escape(q)}", name):
            score = 2
        elif all(any(w.startswith(t) for w in words) for t in tokens):
            score = 3
        elif all(t in name for t in tokens):
            score = 4
        else:
            continue
        scored.append((score, idx, theatre))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [t for _, _, t in scored[:limit]]


# --------------------------------------------------------------------------- provider


class BookMyShowProvider(Provider):
    name = "bookmyshow"
    display_name = "BookMyShow"

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        min_interval: float = 1.0,
        listing_ttl: float = 900.0,
        theatre_ttl: float = 12 * 3600.0,
        regions_snapshot: str | os.PathLike | None = None,
    ) -> None:
        self._timeout = timeout
        self._min_interval = min_interval  # seconds between request starts, to stay polite
        self._listing_ttl = listing_ttl
        self._session: AsyncSession | None = None
        self._regions: list[Region] | None = None
        # Where the last good live city list is saved; None = don't save one.
        self._regions_snapshot = Path(regions_snapshot) if regions_snapshot else None
        self._regions_live = False  # False while _regions came from a saved list
        self._regions_retry_at = 0.0  # monotonic time to try the live list again
        self._regions_error: ProviderError | None = None  # why the live list failed
        self._bms_id: str | None = None
        self._id_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._last_request = 0.0
        self._listing_cache: dict[str, tuple[float, CityMovies]] = {}
        self._theatre_ttl = theatre_ttl
        self._theatre_cache: dict[str, tuple[float, list[Theatre]]] = {}

    # ---- HTTP plumbing

    def _get_session(self) -> AsyncSession:
        if self._session is None:
            self._session = AsyncSession(impersonate="chrome", timeout=self._timeout)
        return self._session

    async def _request(self, url: str, *, params: dict | None = None, headers: dict | None = None):
        async with self._rate_lock:
            wait = self._last_request + self._min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = time.monotonic()
        try:
            return await self._get_session().get(url, params=params, headers=headers)
        except CurlError as e:
            raise ProviderError(f"network error: {str(e)[:150]}") from e

    async def _get_json(self, url: str, *, what: str, params: dict | None = None, headers: dict | None = None) -> Any:
        r = await self._request(url, params=params, headers=headers)
        return parse_json_response(
            r.status_code,
            r.text,
            content_type=r.headers.get("content-type", ""),
            cf_mitigated=r.headers.get("cf-mitigated"),
            what=what,
        )

    async def _ensure_bms_id(self, city: City) -> str:
        """Anonymous visitor id the site sets as the bmsId cookie on a normal page load."""
        if self._bms_id:
            return self._bms_id
        async with self._id_lock:
            if self._bms_id:
                return self._bms_id
            r = await self._request(VISITOR_PAGE_URL.format(slug=city.slug))
            if is_cloudflare_challenge(r.text, r.headers.get("cf-mitigated")):
                raise ProviderBlocked(f"visitor id: blocked by Cloudflare challenge (HTTP {r.status_code})")
            if r.status_code != 200:
                raise ProviderError(f"visitor id: HTTP {r.status_code}")
            value = ""
            for cookie in self._get_session().cookies.jar:
                if cookie.name == "bmsId" and cookie.value:
                    value = cookie.value.strip('"')
            if not BMS_ID_RE.match(value):
                raise ProviderError("visitor id: bmsId cookie missing or malformed")
            self._bms_id = value
            return value

    @staticmethod
    def _api_headers(city: City, bms_id: str) -> dict[str, str]:
        return {
            "accept": "application/json",
            "x-bms-id": bms_id,
            "x-region-code": city.code,
            "x-region-slug": city.slug,
            "x-platform": "DESKTOP",
            "x-platform-code": "DESKTOP-WEB",
            "x-app-code": "WEB",
        }

    async def _api_get(
        self, url: str, city: City, *, what: str, params: dict | None = None, extra_headers: dict | None = None
    ) -> Any:
        """GET a JSON endpoint that needs the visitor id; refresh the id once if it's rejected."""
        for attempt in (1, 2):
            bms_id = await self._ensure_bms_id(city)
            headers = self._api_headers(city, bms_id) | (extra_headers or {})
            try:
                return await self._get_json(url, what=what, params=params, headers=headers)
            except ProviderError as e:
                if attempt == 1 and "x-bms-id" in str(e).lower():
                    log.info("BookMyShow rejected visitor id, fetching a new one")
                    self._bms_id = None
                    continue
                raise
        raise AssertionError("unreachable")

    @staticmethod
    def _check_city(city: City) -> None:
        if not (SLUG_RE.match(city.slug) and REGION_CODE_RE.match(city.code)):
            raise ProviderError(f"invalid BookMyShow city: {city.code!r}/{city.slug!r}")

    # ---- Provider API

    def _saved_regions(self) -> list[Region]:
        """The last good live list (if saved) plus the bundled list, deduped by code."""
        merged: list[Region] = []
        seen: set[str] = set()
        sources = [self._regions_snapshot, BUNDLED_CITIES_PATH] if self._regions_snapshot else [BUNDLED_CITIES_PATH]
        for path in sources:
            for region in read_regions(path):
                if region.city.code not in seen:
                    seen.add(region.city.code)
                    merged.append(region)
        return merged

    async def _load_regions(self) -> list[Region]:
        """The live city list, cached. If it can't be fetched (e.g. Cloudflare blocks the
        server), fall back to a saved list and try the live one again an hour later."""
        if self._regions is not None and (self._regions_live or time.monotonic() < self._regions_retry_at):
            return self._regions
        try:
            regions = parse_regions(await self._get_json(REGIONS_URL, what="regions"))
        except ProviderError as exc:
            saved = self._regions if self._regions is not None else self._saved_regions()
            if not saved:
                raise
            if self._regions is None:
                log.warning(
                    "BookMyShow city list unavailable (%s); using a saved list of %d cities", exc, len(saved)
                )
            self._regions, self._regions_live, self._regions_error = saved, False, exc
            self._regions_retry_at = time.monotonic() + REGIONS_RETRY_SECONDS
            return saved
        if self._regions is not None and not self._regions_live:
            log.info("BookMyShow city list is reachable again")
        self._regions, self._regions_live, self._regions_error = regions, True, None
        if self._regions_snapshot is not None:
            try:
                write_regions(self._regions_snapshot, regions)
            except OSError as e:
                log.warning("Could not save BookMyShow city list to %s: %s", self._regions_snapshot, e)
        return regions

    async def find_city(self, query: str) -> list[City]:
        found = match_cities(await self._load_regions(), query)
        if not found and not self._regions_live and self._regions_error is not None:
            # The saved list may just lack this city, so don't claim it doesn't exist.
            raise type(self._regions_error)(f"{self._regions_error}; {query[:40]!r} isn't in the saved city list")
        return found

    async def _city_movies(self, city: City) -> CityMovies:
        """Now-showing and upcoming listings, each deduped in site order; cached per city.

        A movie in both lists is kept in now_showing only.
        """
        cached = self._listing_cache.get(city.code)
        if cached and time.monotonic() - cached[0] < self._listing_ttl:
            return cached[1]
        now_data = await self._api_get(LISTING_URL.format(kind="movies", slug=city.slug), city, what="now-showing listing")
        now_showing = _dedupe(parse_listing(now_data))
        up_data = await self._api_get(
            LISTING_URL.format(kind="upcoming-movies", slug=city.slug), city, what="upcoming listing"
        )
        showing_ids = {m.id for m in now_showing}
        upcoming = [m for m in _dedupe(parse_listing(up_data)) if m.id not in showing_ids]
        if not now_showing and not upcoming:
            log.warning("BookMyShow listings for %s came back empty", city.slug)
        movies = CityMovies(now_showing=tuple(now_showing), upcoming=tuple(upcoming))
        self._listing_cache[city.code] = (time.monotonic(), movies)
        return movies

    async def _city_listing(self, city: City) -> list[Movie]:
        movies = await self._city_movies(city)
        return [*movies.now_showing, *movies.upcoming]

    async def list_movies(self, city: City) -> CityMovies:
        self._check_city(city)
        return await self._city_movies(city)

    async def _search(self, query: str, city: City) -> list[Movie]:
        q = query.strip()
        if len(q) < SEARCH_MIN_QUERY_LEN:
            return []
        data = await self._api_get(SEARCH_URL, city, what="search", params={"q": q[:100]})
        return parse_search(data, city.slug)

    async def search_movies(self, query: str, city: City) -> list[Movie]:
        if not _norm(query):
            return []
        self._check_city(city)
        listing = await self._city_listing(city)
        try:
            found = await self._search(query, city)
        except ProviderError as e:
            # The city listing still covers now-showing and upcoming titles.
            log.warning("BookMyShow search failed, using city listing only: %s", e)
            found = []
        return rank_movies(query, listing + found)

    async def _showtimes_page(self, movie: Movie, city: City, date_code: str) -> ShowtimesPage:
        """One date's showtimes; each Show's url is the buytickets page for its date."""
        params = {
            "etCodes": movie.id,
            "dateCode": date_code,  # empty -> the site picks the first date that has shows
            "isDesktop": "true",
            "regionCode": city.code,
            "xLocationShared": "false",
            "memberId": "",
            "lsId": "",
            "subCode": "",
            "appCode": "WEB",
            "language": "",
            "refEventCode": "",
        }
        data = await self._api_get(SHOWTIMES_URL, city, what="showtimes", params=params)
        return parse_showtimes_page(data, movie.id, lambda code: booking_url(movie, city, code))

    async def _later_date_page(self, movie: Movie, city: City, date_code: str) -> ShowtimesPage:
        iso = _iso_date(date_code)
        try:
            page = await self._showtimes_page(movie, city, date_code)
        except ProviderError as e:
            raise ProviderError(f"showtimes for {iso}: {e}") from e
        # For a date it doesn't offer, the site silently answers with the first date instead.
        # Trust the response's own dateCode; per-show dates can spill past midnight.
        if page.date_code:
            wrong = page.date_code != date_code
        else:
            wrong = bool(page.show_dates) and iso not in page.show_dates
        if wrong and not page.no_shows:
            got = page.date_code or ",".join(sorted(page.show_dates))
            raise ProviderError(f"showtimes: asked for {iso}, got {str(got)[:40]}")
        return page

    async def check_booking(
        self,
        movie: Movie,
        city: City,
        theatres: Collection[str] = (),
        all_dates: bool = False,
        dates: Collection[str] = (),
    ) -> BookingStatus:
        if not EVENT_CODE_RE.match(movie.id):
            raise ProviderError(f"not a BookMyShow movie code: {movie.id[:20]!r}")
        self._check_city(city)
        if isinstance(theatres, str):  # a lone code, not a collection of characters
            theatres = (theatres,)
        if isinstance(dates, str):
            dates = (dates,)
        wanted = {code for c in theatres if (code := str(c).strip().upper())}
        requested: list[str] = []
        for d in dates:
            code = _date_code(d)
            if code is None:
                log.warning("BookMyShow check_booking: ignoring malformed date %r", str(d)[:20])
            elif code not in requested:
                requested.append(code)
        first = await self._showtimes_page(movie, city, "")
        pages = [first]
        if not first.no_shows:
            fetched = {first.date_code}
            offered = set(first.strip)
            # Dates the caller asked for: fetch each one the strip offers, whatever else we saw.
            for code in sorted(requested):
                if code in fetched:
                    continue
                if code not in offered:
                    log.debug("BookMyShow %s in %s: %s not bookable, skipped", movie.id, city.code, code)
                    continue
                pages.append(await self._later_date_page(movie, city, code))
                fetched.add(code)
            if wanted:
                # Each response covers one date. Walk the strip until every wanted theatre is
                # seen, or to the end with all_dates.
                found: set[str] = set()
                for page in pages:
                    found |= wanted & page.venues.keys()
                seen = set(fetched) | offered
                pending = [d for d in first.strip if d not in fetched]
                while pending and (all_dates or wanted - found):
                    if len(pages) >= MAX_SHOWTIME_DATES:
                        log.warning(
                            "BookMyShow %s in %s: stopped after %d dates, %d dates unchecked, still missing %s",
                            movie.id, city.code, len(pages), len(pending), ",".join(sorted(wanted - found)) or "-",
                        )
                        break
                    code = pending.pop(0)
                    page = await self._later_date_page(movie, city, code)
                    pages.append(page)
                    fetched.add(code)
                    found |= wanted & page.venues.keys()
                    for d in page.strip:
                        if d not in seen:
                            seen.add(d)
                            pending.append(d)
        status = summarize_showtimes(pages)
        date_code = status.show_dates[0].replace("-", "") if status.open and status.show_dates else None
        return replace(status, url=booking_url(movie, city, date_code))

    async def _city_theatres(self, city: City) -> list[Theatre]:
        cached = self._theatre_cache.get(city.code)
        if cached and time.monotonic() - cached[0] < self._theatre_ttl:
            return cached[1]
        params = {"cinemaListCall": "false", "regionCode": city.code, "isFromCinemas": "true", "eventType": "MT"}
        data = await self._api_get(
            CINEMAS_URL, city, what="cinemas", params=params, extra_headers={"x-event-type": "MT"}
        )
        theatres = parse_cinemas(data)
        if theatres:
            self._theatre_cache[city.code] = (time.monotonic(), theatres)
        else:  # not cached: an unknown region also comes back as an empty list
            log.warning("BookMyShow cinema list for %s came back empty", city.slug)
        return theatres

    async def search_theatres(self, query: str, city: City) -> list[Theatre]:
        if not _norm(query):
            return []
        self._check_city(city)
        return match_theatres(await self._city_theatres(city), query)

    async def list_theatres(self, city: City) -> list[Theatre]:
        self._check_city(city)
        return sorted(await self._city_theatres(city), key=lambda t: (t.name.casefold(), t.code))

    async def aclose(self) -> None:
        if self._session is not None:
            session, self._session = self._session, None
            await session.close()
