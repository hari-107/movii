"""Provider contract. BookMyShow implements it first; District and others later."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection

from moviebot.models import BookingStatus, City, CityMovies, Movie, Theatre


class ProviderError(Exception):
    """The provider could not answer: blocked, network failure, or a response we can't parse.

    Raise this instead of returning BookingStatus(open=False) when you don't actually know.
    A wrong "not open" silently suppresses alerts; a ProviderError gets logged and reported.
    """


class ProviderBlocked(ProviderError):
    """The provider's bot protection (e.g. a Cloudflare challenge) refused the request.

    Retrying soon from the same server usually fails too. Cloud servers (datacenter IP
    addresses) are the common cause; the same code usually works from a home connection.
    """


class Provider(ABC):
    name: str  # stable id stored in the DB, e.g. "bookmyshow"
    display_name: str  # shown to users, e.g. "BookMyShow"

    @abstractmethod
    async def find_city(self, query: str) -> list[City]:
        """Cities whose name matches `query` (case-insensitive), best match first."""

    @abstractmethod
    async def search_movies(self, query: str, city: City) -> list[Movie]:
        """Movies matching `query` that the provider lists for `city`, including
        "coming soon" titles that are not bookable yet. Best match first, at most ~10."""

    @abstractmethod
    async def check_booking(
        self,
        movie: Movie,
        city: City,
        theatres: Collection[str] = (),
        all_dates: bool = False,
        dates: Collection[str] = (),
    ) -> BookingStatus:
        """Whether `movie` has bookable showtimes anywhere in `city` right now.

        `theatres` are venue codes someone cares about. When non-empty and the movie is open,
        the result's `venues` must include each of those theatres that has shows on ANY
        bookable date, not just the first date. If you can't establish that (e.g. a later
        date's request fails), raise ProviderError rather than leave a theatre out.

        Every VenueShows returned carries its `shows` for the dates fetched.

        `all_dates=True` (only meaningful with `theatres`): fetch every bookable date rather
        than stopping once each requested theatre has been seen, so those theatres' `shows`
        cover all dates (needed to match price limits against later days).

        `dates` (ISO dates): also fetch each of these that the provider lists as bookable,
        even if every requested theatre was already seen. Used by the near-showtime checks,
        e.g. today and tomorrow when the "45 min before" window crosses midnight. A listed
        date whose fetch fails raises ProviderError; an unlisted date is skipped.
        """

    async def search_theatres(self, query: str, city: City) -> list[Theatre]:
        """Theatres in `city` whose name matches `query`, best match first, at most ~10."""
        raise NotImplementedError(f"{self.display_name} doesn't support theatre search yet")

    async def list_theatres(self, city: City) -> list[Theatre]:
        """Every theatre the provider lists in `city`, sorted by name."""
        raise NotImplementedError(f"{self.display_name} doesn't support theatre listing yet")

    async def list_movies(self, city: City) -> CityMovies:
        """Movies the provider lists in `city`: now showing, and coming soon."""
        raise NotImplementedError(f"{self.display_name} doesn't support movie listing yet")

    async def aclose(self) -> None:
        """Release HTTP sessions. Override if you hold any."""
