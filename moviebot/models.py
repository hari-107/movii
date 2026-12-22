"""Shared data types. Every module codes against these; do not change field names."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class City:
    code: str  # provider-specific region code, e.g. BookMyShow "BANG"
    name: str  # display name, e.g. "Bengaluru"
    slug: str  # URL slug, e.g. "bengaluru"


@dataclass(frozen=True)
class Movie:
    id: str  # provider-specific id, e.g. BookMyShow event code "ET00123456"
    title: str
    url: str | None = None  # public page for this movie in the chosen city
    language: str | None = None
    release_date: str | None = None  # ISO date if known


@dataclass(frozen=True)
class Theatre:
    code: str  # provider-specific venue code, e.g. BookMyShow "PVOO"
    name: str  # display name, e.g. "PVR: Orion Mall, Dr Rajkumar Road"


# Show.availability values, from the provider's own showtimes legend. Only the two "hurry"
# ones are acted on (an urgency hint in alerts); anything else reads as no hint.
AVAILABILITY_SOLD_OUT = "sold_out"
AVAILABILITY_ALMOST_FULL = "almost_full"
AVAILABILITY_FILLING_FAST = "filling_fast"
AVAILABILITY_AVAILABLE = "available"

# Screen-format filters offered per favourite theatre. The value is matched against
# Show.screen case-insensitively as a substring, because providers spell formats freely
# ("LASER ATMOS", "4K DOLBY  ATMOS", "DOLBY 7.1").
FORMAT_IMAX = "IMAX"
FORMAT_ATMOS = "ATMOS"
FORMAT_4DX = "4DX"
FORMAT_LASER = "LASER"
FORMAT_GOLD = "GOLD"
# Offered in the UI and accepted from the database, in menu order. Anything outside this is
# ignored when read back, so a token dropped in a later version can't break an old row.
SCREEN_FORMATS: tuple[str, ...] = (
    FORMAT_IMAX, FORMAT_ATMOS, FORMAT_4DX, FORMAT_LASER, FORMAT_GOLD,
)


@dataclass(frozen=True)
class PriceBand:
    """A ticket price range the provider tags a show with, in rupees, e.g. 101-200."""

    low: int
    high: int | None  # None = open-ended, e.g. "Above ₹1500" -> PriceBand(1501, None)


@dataclass(frozen=True)
class Show:
    """One showtime of the movie at one theatre."""

    start: str  # ISO-8601 with UTC offset, e.g. "2026-12-16T18:50:00+05:30"
    available: bool  # False when sold out
    price_bands: tuple[PriceBand, ...] = ()  # empty = provider didn't say
    session_id: str | None = None
    screen: str | None = None  # e.g. "GOLD", "DOLBY ATMOS"
    booking_closes: str | None = None  # ISO-8601 with offset; when online booking stops
    url: str | None = None  # booking page for this show's date at the provider
    # How full the show is, one of AVAILABILITY_* below; None = the provider didn't say.
    # `available` stays the only thing alerts are gated on; this is for the urgency hint.
    availability: str | None = None


@dataclass(frozen=True)
class VenueShows:
    """A theatre that has at least one bookable show for the movie."""

    theatre: Theatre
    dates: tuple[str, ...] = ()  # ISO dates with shows at this theatre, among dates checked
    shows: tuple[Show, ...] = ()  # every show seen at this theatre among dates checked, by start


@dataclass(frozen=True)
class FavouriteTheatre:
    """A user's favourite theatre in a city, with that user's alert rule for it."""

    theatre: Theatre
    # Rupees. Only shows that may have tickets at or under this, per price_ok().
    # None = any price.
    max_price: int | None = None
    # None = alert once, when the movie has a matching show there (bookings open).
    # N = alert for each matching show once it is N minutes or less from starting.
    before_show_minutes: int | None = None
    # Per-movie budgets at this theatre, overriding max_price for that movie:
    # (movie_id, price) pairs. price None = any price for that movie, even if max_price is set.
    movie_prices: tuple[tuple[str, int | None], ...] = ()
    # Screen formats to alert for, e.g. ("IMAX",). Empty = any format. New fields go after
    # movie_prices: callers construct this positionally.
    formats: tuple[str, ...] = ()

    def price_for(self, movie_id: str) -> int | None:
        """The price limit that applies to one movie here: its own budget, else max_price."""
        for mid, price in self.movie_prices:
            if mid == movie_id:
                return price
        return self.max_price

    def has_movie_budget(self, movie_id: str) -> bool:
        return any(mid == movie_id for mid, _ in self.movie_prices)

    def for_movie(self, movie_id: str) -> FavouriteTheatre:
        """This favourite as it applies to one movie: max_price resolved, overrides dropped.
        The poller evaluates watches with these, so describe()/show_matches() see the
        movie's own budget."""
        return replace(self, max_price=self.price_for(movie_id), movie_prices=())

    def describe(self) -> str:
        """Plain text (caller escapes), e.g. "IMAX · up to ₹200 · 45 min before each show"."""
        price = f"up to ₹{self.max_price}" if self.max_price is not None else "any price"
        if self.before_show_minutes is not None:
            m = self.before_show_minutes
            # Whole hours from 2 h up read as hours ("2 h"); 60 stays "60 min" to match the menu.
            amount = f"{m // 60} h" if m >= 120 and m % 60 == 0 else f"{m} min"
            timing = f"{amount} before each show"
        else:
            timing = "when bookings open"
        parts = [" / ".join(self.formats)] if self.formats else []
        return " · ".join([*parts, price, timing])

    def show_matches(self, show: Show) -> bool:
        """Show is not sold out and may have tickets within this favourite's price limit,
        in one of its screen formats."""
        return (
            show.available
            and price_ok(show, self.max_price)
            and format_ok(show, self.formats)
        )


def price_ok(show: Show, max_price: int | None) -> bool:
    """True if the show may have tickets at or under `max_price` rupees.

    Bands are coarse, so a band counts if its LOW end is within the limit: a ₹150 limit
    matches a ₹101-200 band. A show with no band information counts as a match, so a
    missing tag can't silently suppress an alert.
    """
    if max_price is None or not show.price_bands:
        return True
    return any(band.low <= max_price for band in show.price_bands)


def format_ok(show: Show, formats: Collection[str]) -> bool:
    """True if the show is in one of `formats` (empty = any format).

    Matched case-insensitively as a substring, because providers spell formats freely:
    "LASER ATMOS" and "4K DOLBY  ATMOS" both count as ATMOS. A show whose screen the
    provider didn't report counts as a match, for the same reason price_ok is generous
    about a missing price band: a field the site stops sending must not silently
    suppress every alert a user asked for.
    """
    if not formats:
        return True
    screen = (show.screen or "").upper()
    if not screen:
        return True
    return any(f.upper() in screen for f in formats)


@dataclass(frozen=True)
class CityMovies:
    now_showing: tuple[Movie, ...] = ()
    upcoming: tuple[Movie, ...] = ()


@dataclass(frozen=True)
class BookingStatus:
    open: bool  # True once at least one showtime is bookable in the city
    url: str | None = None  # where the user should go to book
    show_dates: tuple[str, ...] = ()  # ISO dates that have shows, if known
    theatre_count: int | None = None
    detail: str | None = None  # short human-readable note, for logs
    # Theatres with shows. Always includes every theatre requested via check_booking(theatres=...)
    # that has shows on any bookable date; other theatres may or may not be listed.
    venues: tuple[VenueShows, ...] = ()


@dataclass(frozen=True)
class Watch:
    """One user's request to be told when a movie opens in a city on a provider."""

    id: int
    chat_id: int
    provider: str  # Provider.name, e.g. "bookmyshow"
    city: City
    movie: Movie
    created_at: str  # ISO-8601 UTC
    notified_at: str | None = None  # set once the final alert was sent; the watch is then done
    # Set once the "open in your city, not yet at your theatres" alert was sent.
    city_notified_at: str | None = None


@dataclass(frozen=True)
class Target:
    """A distinct (provider, city, movie) that at least one un-notified watch needs checked."""

    provider: str
    city: City
    movie: Movie
    watch_ids: tuple[int, ...] = field(default_factory=tuple)
    # Union of favourite theatre codes (for this provider + city) of the users behind watch_ids.
    # Passed to Provider.check_booking(theatres=...). Empty = nobody has favourites here.
    theatres: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class UserRecord:
    """A chat that has used (or tried to use) the bot. Admin views only."""

    chat_id: int
    name: str | None  # first name (or chat title), as Telegram last reported it
    username: str | None  # without "@"
    status: str  # "unknown" | "allowed" | "blocked"; see moviebot.access
    first_seen: str  # ISO-8601 UTC
    last_seen: str  # ISO-8601 UTC
    requested_at: str | None = None  # when the admin was last asked to allow this chat
    active_watches: int = 0  # un-notified watches


@dataclass(frozen=True)
class CommandOverride:
    """The admin's edits to one user command. Absent fields mean "as built"."""

    command: str  # canonical name, e.g. "watch"
    alias: str | None = None  # name shown in menus and accepted when typed, e.g. "follow"
    description: str | None = None  # menu text
    hidden: bool = False  # left out of menus and /help; still works when typed
    admin_only: bool = False  # only the admin may run it (and its buttons)
