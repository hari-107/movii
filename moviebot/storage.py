"""SQLite persistence. Interface is fixed; the storage agent fills in the bodies."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from collections.abc import Collection
from pathlib import Path

from moviebot.models import City, FavouriteTheatre, Movie, Target, Theatre, Watch

# Schema v1: the original tables. Kept verbatim so a fresh DB replays the same history as an
# upgraded one. Statements are separated by ";" and run one at a time (see _migrate).
_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS user_cities (
    chat_id     INTEGER NOT NULL,
    provider    TEXT    NOT NULL,
    city_code   TEXT    NOT NULL,
    city_name   TEXT    NOT NULL,
    city_slug   TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    PRIMARY KEY (chat_id, provider)
);

CREATE TABLE IF NOT EXISTS watches (
    id                  INTEGER PRIMARY KEY,
    chat_id             INTEGER NOT NULL,
    provider            TEXT    NOT NULL,
    city_code           TEXT    NOT NULL,
    city_name           TEXT    NOT NULL,
    city_slug           TEXT    NOT NULL,
    movie_id            TEXT    NOT NULL,
    movie_title         TEXT    NOT NULL,
    movie_url           TEXT,
    movie_language      TEXT,
    movie_release_date  TEXT,
    created_at          TEXT    NOT NULL,
    notified_at         TEXT,
    UNIQUE (chat_id, provider, city_code, movie_id)
);

CREATE INDEX IF NOT EXISTS idx_watches_pending
    ON watches (notified_at, provider, city_code, movie_id);
"""

# Schema v2: favourite theatres per (user, provider, city), and the "open in your city" alert.
_SCHEMA_V2 = """
ALTER TABLE watches ADD COLUMN city_notified_at TEXT;

CREATE TABLE IF NOT EXISTS favourite_theatres (
    chat_id       INTEGER NOT NULL,
    provider      TEXT    NOT NULL,
    city_code     TEXT    NOT NULL,
    theatre_code  TEXT    NOT NULL,
    theatre_name  TEXT    NOT NULL,
    created_at    TEXT    NOT NULL,
    PRIMARY KEY (chat_id, provider, city_code, theatre_code)
);

CREATE INDEX IF NOT EXISTS idx_favourite_theatres_city
    ON favourite_theatres (provider, city_code, chat_id, theatre_code);
"""

# Schema v3: per-favourite alert rules (NULL = any price / alert when bookings open, the v2
# behaviour), and the per-theatre alerts already sent for each watch. Rows in theatre_alerts
# go with their watch (ON DELETE CASCADE; foreign_keys is ON for every connection). The
# primary key starts with watch_id, so it also serves lookups and cascades by watch.
_SCHEMA_V3 = """
ALTER TABLE favourite_theatres ADD COLUMN max_price INTEGER;

ALTER TABLE favourite_theatres ADD COLUMN before_show_minutes INTEGER;

CREATE TABLE IF NOT EXISTS theatre_alerts (
    watch_id      INTEGER NOT NULL REFERENCES watches (id) ON DELETE CASCADE,
    theatre_code  TEXT    NOT NULL,
    show_key      TEXT    NOT NULL,
    sent_at       TEXT    NOT NULL,
    PRIMARY KEY (watch_id, theatre_code, show_key)
);
"""

# Schema v4: per-movie budgets at a favourite theatre. A row overrides the favourite's
# max_price for one movie; a NULL max_price row means "any price for this movie", which is
# not the same as having no row (no row = the theatre default applies). Rows go with their
# favourite (ON DELETE CASCADE on the favourite's full primary key). The primary key starts
# with (chat_id, provider, city_code), so it also serves list_favourites, remove_watch and
# the cascade.
_SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS movie_budgets (
    chat_id       INTEGER NOT NULL,
    provider      TEXT    NOT NULL,
    city_code     TEXT    NOT NULL,
    theatre_code  TEXT    NOT NULL,
    movie_id      TEXT    NOT NULL,
    max_price     INTEGER,
    created_at    TEXT    NOT NULL,
    PRIMARY KEY (chat_id, provider, city_code, theatre_code, movie_id),
    FOREIGN KEY (chat_id, provider, city_code, theatre_code)
        REFERENCES favourite_theatres (chat_id, provider, city_code, theatre_code)
        ON DELETE CASCADE
)
"""

# _MIGRATIONS[i] takes the DB from user_version i to i + 1. Append new steps; never edit old ones.
_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, _SCHEMA_V4)
SCHEMA_VERSION = 4
assert len(_MIGRATIONS) == SCHEMA_VERSION

_WATCH_COLS = (
    "id, chat_id, provider, city_code, city_name, city_slug, movie_id, movie_title, "
    "movie_url, movie_language, movie_release_date, created_at, notified_at, city_notified_at"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_watch(row: sqlite3.Row) -> Watch:
    return Watch(
        id=row["id"],
        chat_id=row["chat_id"],
        provider=row["provider"],
        city=City(code=row["city_code"], name=row["city_name"], slug=row["city_slug"]),
        movie=Movie(
            id=row["movie_id"],
            title=row["movie_title"],
            url=row["movie_url"],
            language=row["movie_language"],
            release_date=row["movie_release_date"],
        ),
        created_at=row["created_at"],
        notified_at=row["notified_at"],
        city_notified_at=row["city_notified_at"],
    )


class Store:
    def __init__(self, path: str) -> None:
        """Open (creating parent dirs, tables and indexes if needed) the DB at `path`.
        `":memory:"` must work for tests."""
        in_memory = path == ":memory:" or path.startswith("file::memory:")
        if not in_memory:
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit; multi-statement writes use explicit transactions.
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if not in_memory:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA busy_timeout = 5000")
        self._migrate()

    def _migrate(self) -> None:
        version = self._user_version()
        self._check_version(version)
        if version == SCHEMA_VERSION:
            return
        # All pending steps run in one transaction: a failure leaves the DB at its old version.
        with self._tx():
            # Re-read under the write lock in case another process migrated meanwhile.
            version = self._user_version()
            self._check_version(version)
            for script in _MIGRATIONS[version:]:
                # executescript() would COMMIT implicitly; run statements one by one instead.
                for stmt in script.split(";"):
                    if stmt.strip():
                        self._conn.execute(stmt)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _user_version(self) -> int:
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    @staticmethod
    def _check_version(version: int) -> None:
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {version} is newer than supported {SCHEMA_VERSION}"
            )

    def _tx(self) -> _Transaction:
        return _Transaction(self._conn)

    def close(self) -> None:
        self._conn.close()

    # --- per-user city, one per provider -------------------------------------------------
    def set_user_city(self, chat_id: int, provider: str, city: City) -> None:
        self._conn.execute(
            """
            INSERT INTO user_cities (chat_id, provider, city_code, city_name, city_slug, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, provider) DO UPDATE SET
                city_code = excluded.city_code,
                city_name = excluded.city_name,
                city_slug = excluded.city_slug,
                updated_at = excluded.updated_at
            """,
            (chat_id, provider, city.code, city.name, city.slug, _now()),
        )

    def get_user_city(self, chat_id: int, provider: str) -> City | None:
        row = self._conn.execute(
            "SELECT city_code, city_name, city_slug FROM user_cities"
            " WHERE chat_id = ? AND provider = ?",
            (chat_id, provider),
        ).fetchone()
        if row is None:
            return None
        return City(code=row["city_code"], name=row["city_name"], slug=row["city_slug"])

    # --- watches ---------------------------------------------------------------------------
    def add_watch(self, chat_id: int, provider: str, city: City, movie: Movie) -> tuple[Watch, bool]:
        """Insert a watch. Unique on (chat_id, provider, city.code, movie.id).
        If it already exists, return (existing, False); if that existing watch was already
        notified, reset notified_at (and city_notified_at) to None so the user gets alerted again.
        Otherwise return (new_watch, True)."""
        with self._tx():
            cur = self._conn.execute(
                """
                INSERT INTO watches (chat_id, provider, city_code, city_name, city_slug,
                    movie_id, movie_title, movie_url, movie_language, movie_release_date,
                    created_at, notified_at, city_notified_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                ON CONFLICT (chat_id, provider, city_code, movie_id) DO NOTHING
                """,
                (
                    chat_id, provider, city.code, city.name, city.slug,
                    movie.id, movie.title, movie.url, movie.language, movie.release_date,
                    _now(),
                ),
            )
            created = cur.rowcount == 1
            if not created:
                # A finished (notified) watch starts over: forget the per-theatre alerts it
                # sent. An active watch keeps them, so a duplicate add doesn't repeat alerts.
                self._conn.execute(
                    """
                    DELETE FROM theatre_alerts WHERE watch_id = (
                        SELECT id FROM watches
                        WHERE chat_id = ? AND provider = ? AND city_code = ? AND movie_id = ?
                            AND notified_at IS NOT NULL
                    )
                    """,
                    (chat_id, provider, city.code, movie.id),
                )
                # Existing watch: re-arm it and refresh movie details. Optional fields
                # keep their stored value when the new Movie doesn't carry one.
                self._conn.execute(
                    """
                    UPDATE watches SET
                        notified_at = NULL,
                        city_notified_at = NULL,
                        movie_title = ?,
                        movie_url = COALESCE(?, movie_url),
                        movie_language = COALESCE(?, movie_language),
                        movie_release_date = COALESCE(?, movie_release_date)
                    WHERE chat_id = ? AND provider = ? AND city_code = ? AND movie_id = ?
                    """,
                    (
                        movie.title, movie.url, movie.language, movie.release_date,
                        chat_id, provider, city.code, movie.id,
                    ),
                )
            row = self._conn.execute(
                f"SELECT {_WATCH_COLS} FROM watches"
                " WHERE chat_id = ? AND provider = ? AND city_code = ? AND movie_id = ?",
                (chat_id, provider, city.code, movie.id),
            ).fetchone()
        return _row_to_watch(row), created

    def get_watch(self, watch_id: int) -> Watch | None:
        row = self._conn.execute(
            f"SELECT {_WATCH_COLS} FROM watches WHERE id = ?", (watch_id,)
        ).fetchone()
        return _row_to_watch(row) if row is not None else None

    def list_watches(self, chat_id: int, include_notified: bool = False) -> list[Watch]:
        """This user's watches, newest first. Active (un-notified) only unless asked."""
        sql = f"SELECT {_WATCH_COLS} FROM watches WHERE chat_id = ?"
        if not include_notified:
            sql += " AND notified_at IS NULL"
        sql += " ORDER BY created_at DESC, id DESC"
        return [_row_to_watch(r) for r in self._conn.execute(sql, (chat_id,))]

    def remove_watch(self, chat_id: int, watch_id: int) -> bool:
        """Delete if it belongs to chat_id. True if a row was deleted.
        Also drops this user's movie budgets for that movie in the watch's provider + city."""
        with self._tx():
            row = self._conn.execute(
                "SELECT provider, city_code, movie_id FROM watches WHERE id = ? AND chat_id = ?",
                (watch_id, chat_id),
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "DELETE FROM watches WHERE id = ? AND chat_id = ?", (watch_id, chat_id)
            )
            self._conn.execute(
                "DELETE FROM movie_budgets"
                " WHERE chat_id = ? AND provider = ? AND city_code = ? AND movie_id = ?",
                (chat_id, row["provider"], row["city_code"], row["movie_id"]),
            )
        return True

    # --- favourite theatres, per user + provider + city ------------------------------------
    # Venue codes are city-specific, so favourites are scoped to a city. They apply to all of
    # the user's watches in that city, read at check time (not frozen when a watch is made).
    MAX_FAVOURITE_THEATRES = 10

    def add_favourite_theatre(self, chat_id: int, provider: str, city: City, theatre: Theatre) -> bool:
        """Add a favourite. True if added; False if it was already a favourite (name refreshed).
        Raises ValueError if the user already has MAX_FAVOURITE_THEATRES in this city."""
        key = (chat_id, provider, city.code, theatre.code)
        # BEGIN IMMEDIATE takes the write lock first, so the cap check and insert can't race.
        with self._tx():
            cur = self._conn.execute(
                "UPDATE favourite_theatres SET theatre_name = ?"
                " WHERE chat_id = ? AND provider = ? AND city_code = ? AND theatre_code = ?",
                (theatre.name, *key),
            )
            if cur.rowcount > 0:
                return False
            count = self._conn.execute(
                "SELECT COUNT(*) FROM favourite_theatres"
                " WHERE chat_id = ? AND provider = ? AND city_code = ?",
                (chat_id, provider, city.code),
            ).fetchone()[0]
            if count >= self.MAX_FAVOURITE_THEATRES:
                raise ValueError(
                    f"at most {self.MAX_FAVOURITE_THEATRES} favourite theatres per city"
                )
            self._conn.execute(
                "INSERT INTO favourite_theatres"
                " (chat_id, provider, city_code, theatre_code, theatre_name, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (*key, theatre.name, _now()),
            )
        return True

    def remove_favourite_theatre(self, chat_id: int, provider: str, city_code: str, theatre_code: str) -> bool:
        """True if a row was deleted."""
        cur = self._conn.execute(
            "DELETE FROM favourite_theatres"
            " WHERE chat_id = ? AND provider = ? AND city_code = ? AND theatre_code = ?",
            (chat_id, provider, city_code, theatre_code),
        )
        return cur.rowcount > 0

    def list_favourite_theatres(self, chat_id: int, provider: str, city_code: str) -> list[Theatre]:
        """This user's favourites in the city, in the order they were added."""
        rows = self._conn.execute(
            "SELECT theatre_code, theatre_name FROM favourite_theatres"
            " WHERE chat_id = ? AND provider = ? AND city_code = ?"
            " ORDER BY created_at ASC, rowid ASC",
            (chat_id, provider, city_code),
        )
        return [Theatre(code=r["theatre_code"], name=r["theatre_name"]) for r in rows]

    # --- favourite theatre alert rules (schema v3) -----------------------------------------
    def list_favourites(self, chat_id: int, provider: str, city_code: str) -> list[FavouriteTheatre]:
        """Like list_favourite_theatres, but with each favourite's alert rule."""
        key = (chat_id, provider, city_code)
        rows = self._conn.execute(
            "SELECT theatre_code, theatre_name, max_price, before_show_minutes"
            " FROM favourite_theatres"
            " WHERE chat_id = ? AND provider = ? AND city_code = ?"
            " ORDER BY created_at ASC, rowid ASC",
            key,
        ).fetchall()
        if not rows:
            return []
        # One query for all of this user's budgets in the city (no per-favourite lookups).
        # A budget changed between the two reads is picked up on the next call.
        prices: dict[str, list[tuple[str, int | None]]] = {}
        for b in self._conn.execute(
            "SELECT theatre_code, movie_id, max_price FROM movie_budgets"
            " WHERE chat_id = ? AND provider = ? AND city_code = ?"
            " ORDER BY theatre_code, movie_id",
            key,
        ):
            prices.setdefault(b["theatre_code"], []).append((b["movie_id"], b["max_price"]))
        return [
            FavouriteTheatre(
                theatre=Theatre(code=r["theatre_code"], name=r["theatre_name"]),
                max_price=r["max_price"],
                before_show_minutes=r["before_show_minutes"],
                movie_prices=tuple(prices.get(r["theatre_code"], ())),
            )
            for r in rows
        ]

    def set_favourite_max_price(
        self, chat_id: int, provider: str, city_code: str, theatre_code: str, max_price: int | None
    ) -> bool:
        """Set or clear (None) the price limit, in rupees. False if no such favourite.
        Raises ValueError for a price < 1."""
        if max_price is not None and max_price < 1:
            raise ValueError("max_price must be at least 1 rupee")
        return self._set_favourite_rule(
            "max_price", max_price, chat_id, provider, city_code, theatre_code
        )

    def set_favourite_before_show(
        self, chat_id: int, provider: str, city_code: str, theatre_code: str, minutes: int | None
    ) -> bool:
        """Set (N minutes) or clear (None = alert when bookings open) the per-show timing.
        False if no such favourite. Raises ValueError unless 1 <= minutes <= 720."""
        if minutes is not None and not 1 <= minutes <= 720:
            raise ValueError("minutes must be between 1 and 720")
        return self._set_favourite_rule(
            "before_show_minutes", minutes, chat_id, provider, city_code, theatre_code
        )

    def _set_favourite_rule(
        self, column: str, value: int | None,
        chat_id: int, provider: str, city_code: str, theatre_code: str,
    ) -> bool:
        # `column` is one of two literals from the setters above, never user input.
        assert column in ("max_price", "before_show_minutes")
        cur = self._conn.execute(
            f"UPDATE favourite_theatres SET {column} = ?"
            " WHERE chat_id = ? AND provider = ? AND city_code = ? AND theatre_code = ?",
            (value, chat_id, provider, city_code, theatre_code),
        )
        return cur.rowcount > 0

    # --- per-movie budgets at a favourite theatre (schema v4) ------------------------------
    # A budget overrides the favourite's max_price for one movie at that theatre. Timing
    # (before_show_minutes) stays per theatre. list_favourites fills
    # FavouriteTheatre.movie_prices from these rows. Budgets go with their favourite
    # (remove_favourite_theatre) and with their watch (remove_watch drops that user's budgets
    # for that movie in that city). add_watch, including a re-arm, keeps them.
    def set_movie_budget(
        self, chat_id: int, provider: str, city_code: str, theatre_code: str,
        movie_id: str, max_price: int | None,
    ) -> bool:
        """Give one movie its own price limit at one favourite theatre (insert or update).
        max_price None = any price for this movie, even if the theatre has a default limit.
        False if no such favourite. Raises ValueError for a price < 1."""
        if max_price is not None and max_price < 1:
            raise ValueError("max_price must be at least 1 rupee")
        key = (chat_id, provider, city_code, theatre_code)
        with self._tx():
            exists = self._conn.execute(
                "SELECT 1 FROM favourite_theatres"
                " WHERE chat_id = ? AND provider = ? AND city_code = ? AND theatre_code = ?",
                key,
            ).fetchone()
            if exists is None:
                return False
            # An update keeps the row's created_at.
            self._conn.execute(
                "INSERT INTO movie_budgets"
                " (chat_id, provider, city_code, theatre_code, movie_id, max_price, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (chat_id, provider, city_code, theatre_code, movie_id)"
                " DO UPDATE SET max_price = excluded.max_price",
                (*key, movie_id, max_price, _now()),
            )
        return True

    def clear_movie_budget(
        self, chat_id: int, provider: str, city_code: str, theatre_code: str, movie_id: str
    ) -> bool:
        """Drop the movie's own budget so the theatre default applies again.
        True if a row was deleted."""
        cur = self._conn.execute(
            "DELETE FROM movie_budgets WHERE chat_id = ? AND provider = ? AND city_code = ?"
            " AND theatre_code = ? AND movie_id = ?",
            (chat_id, provider, city_code, theatre_code, movie_id),
        )
        return cur.rowcount > 0

    # --- per-theatre alerts already sent (schema v3) ---------------------------------------
    # A key is (theatre_code, show_key). The poller uses show_key "open" for the one-off
    # "bookings open at this theatre" alert, and the show's start (ISO string) for per-show
    # alerts. Rows go when their watch is removed, and when add_watch re-arms a watch that
    # had been notified (notified_at set). A duplicate add of an active watch keeps them.
    def sent_theatre_alerts(self, watch_ids: Collection[int]) -> dict[int, set[tuple[str, str]]]:
        """Keys already sent, per watch id. Watches with none are absent from the dict."""
        ids = list(set(watch_ids))
        if not ids:
            return {}
        placeholders = ", ".join("?" * len(ids))
        sent: dict[int, set[tuple[str, str]]] = {}
        for row in self._conn.execute(
            "SELECT watch_id, theatre_code, show_key FROM theatre_alerts"
            f" WHERE watch_id IN ({placeholders})",
            ids,
        ):
            sent.setdefault(row["watch_id"], set()).add((row["theatre_code"], row["show_key"]))
        return sent

    def record_theatre_alerts(
        self, watch_id: int, keys: Collection[tuple[str, str]], when: str | None = None
    ) -> None:
        """Remember these keys as sent (ISO-8601 UTC, default now). Existing keys are kept
        as they are. Empty `keys` is a no-op. A watch that no longer exists (removed while
        the poller was sending) records nothing instead of failing the foreign key."""
        if not keys:
            return
        when = when or _now()
        with self._tx():
            self._conn.executemany(
                "INSERT OR IGNORE INTO theatre_alerts (watch_id, theatre_code, show_key, sent_at)"
                " SELECT id, ?, ?, ? FROM watches WHERE id = ?",
                [(theatre_code, show_key, when, watch_id) for theatre_code, show_key in keys],
            )

    # --- poller ----------------------------------------------------------------------------
    def pending_targets(self) -> list[Target]:
        """One Target per distinct (provider, city.code, movie.id) with >=1 un-notified watch,
        with all those watch ids. Ordered by oldest watch first. `theatres` is the sorted union
        of favourite theatre codes, for that provider + city, of the users behind those watches.
        A watch with city_notified_at set is still pending; only notified_at ends it."""
        rows = self._conn.execute(
            f"SELECT {_WATCH_COLS} FROM watches WHERE notified_at IS NULL"
            " ORDER BY created_at ASC, id ASC"
        ).fetchall()
        # Rows arrive oldest first, so the first row seen for a key is that group's oldest
        # watch (City/Movie come from it), and dict insertion order is the group order.
        groups: dict[tuple[str, str, str], tuple[sqlite3.Row, list[int]]] = {}
        for row in rows:
            key = (row["provider"], row["city_code"], row["movie_id"])
            if key in groups:
                groups[key][1].append(row["id"])
            else:
                groups[key] = (row, [row["id"]])
        # One query for every group's favourites (no per-target lookups). Runs outside the
        # first SELECT's snapshot; a key that appeared in between is simply ignored, and a
        # favourite changed in between is picked up on the next poll.
        theatres: dict[tuple[str, str, str], set[str]] = {}
        for row in self._conn.execute(
            """
            SELECT DISTINCT w.provider, w.city_code, w.movie_id, f.theatre_code
            FROM watches AS w
            JOIN favourite_theatres AS f
                ON f.provider = w.provider AND f.city_code = w.city_code AND f.chat_id = w.chat_id
            WHERE w.notified_at IS NULL
            """
        ):
            key = (row["provider"], row["city_code"], row["movie_id"])
            theatres.setdefault(key, set()).add(row["theatre_code"])
        targets = []
        for key, (first, ids) in groups.items():
            w = _row_to_watch(first)
            targets.append(
                Target(
                    provider=w.provider,
                    city=w.city,
                    movie=w.movie,
                    watch_ids=tuple(sorted(ids)),
                    theatres=tuple(sorted(theatres.get(key, ()))),
                )
            )
        return targets

    def mark_notified(self, watch_ids: list[int], when: str | None = None) -> None:
        """Set notified_at (ISO-8601 UTC, default now) on the given watches."""
        if not watch_ids:
            return
        when = when or _now()
        with self._tx():
            self._conn.executemany(
                "UPDATE watches SET notified_at = ? WHERE id = ?",
                [(when, wid) for wid in watch_ids],
            )

    def mark_city_notified(self, watch_ids: list[int], when: str | None = None) -> None:
        """Set city_notified_at (ISO-8601 UTC, default now): the "open in your city, not yet
        at your theatres" alert was sent. The watch stays pending."""
        if not watch_ids:
            return
        when = when or _now()
        with self._tx():
            self._conn.executemany(
                "UPDATE watches SET city_notified_at = ? WHERE id = ?",
                [(when, wid) for wid in watch_ids],
            )


class _Transaction:
    """BEGIN IMMEDIATE ... COMMIT/ROLLBACK on an autocommit connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self._conn.execute("COMMIT")
        else:
            self._conn.execute("ROLLBACK")
