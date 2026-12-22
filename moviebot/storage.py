"""SQLite persistence. Interface is fixed; the storage agent fills in the bodies."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from collections.abc import Collection
from pathlib import Path

from moviebot.access import USER_STATUSES
from moviebot.models import (
    SCREEN_FORMATS,
    City, CommandOverride, FavouriteTheatre, Movie, Target, Theatre, UserRecord, Watch,
)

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

# Schema v5: admin data. `users` has one row per chat that has used (or tried to use) the bot;
# `settings` holds the admin's key/value settings; `command_overrides` holds the admin's edits
# to user commands (alias UNIQUE as a backstop: moviebot.access validates clashes first).
# The backfill gives every chat already in the DB a users row (status unknown, no name), with
# first_seen/last_seen the earliest/latest of its user_cities.updated_at, watches.created_at
# and favourite_theatres.created_at. A movie_budgets row always has a favourite, so the
# backfill needn't read that table.
_SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS users (
    chat_id       INTEGER PRIMARY KEY,
    name          TEXT,
    username      TEXT,
    status        TEXT    NOT NULL DEFAULT 'unknown'
                  CHECK (status IN ('unknown', 'allowed', 'blocked')),
    first_seen    TEXT    NOT NULL,
    last_seen     TEXT    NOT NULL,
    requested_at  TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS command_overrides (
    command      TEXT    PRIMARY KEY,
    alias        TEXT    UNIQUE,
    description  TEXT,
    hidden       INTEGER NOT NULL DEFAULT 0,
    admin_only   INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT    NOT NULL
);

INSERT INTO users (chat_id, status, first_seen, last_seen)
SELECT chat_id, 'unknown', MIN(seen), MAX(seen)
FROM (
    SELECT chat_id, updated_at AS seen FROM user_cities
    UNION ALL
    SELECT chat_id, created_at FROM watches
    UNION ALL
    SELECT chat_id, created_at FROM favourite_theatres
)
GROUP BY chat_id
"""

# Schema v6: per-favourite screen-format filter (NULL = any format, the v5 behaviour), and
# per-user quiet hours. Quiet hours are stored as minutes from midnight in the provider's
# local time; start > end means the window crosses midnight, and NULL means no quiet hours.
# A row in user_prefs is created on demand, so a chat without one simply has no preferences.
_SCHEMA_V6 = """
ALTER TABLE favourite_theatres ADD COLUMN formats TEXT;

CREATE TABLE IF NOT EXISTS user_prefs (
    chat_id      INTEGER PRIMARY KEY,
    quiet_start  INTEGER,
    quiet_end    INTEGER,
    updated_at   TEXT    NOT NULL
)
"""

# _MIGRATIONS[i] takes the DB from user_version i to i + 1. Append new steps; never edit old ones.
_MIGRATIONS: tuple[str, ...] = (
    _SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, _SCHEMA_V4, _SCHEMA_V5, _SCHEMA_V6,
)
SCHEMA_VERSION = 6
assert len(_MIGRATIONS) == SCHEMA_VERSION

_WATCH_COLS = (
    "id, chat_id, provider, city_code, city_name, city_slug, movie_id, movie_title, "
    "movie_url, movie_language, movie_release_date, created_at, notified_at, city_notified_at"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _encode_formats(formats: Collection[str]) -> str | None:
    """Screen formats -> the stored string. None (no filter) when nothing is recognised, so a
    row never holds a value show_matches would ignore anyway."""
    kept = [f for f in SCREEN_FORMATS if f in {str(x).strip().upper() for x in formats}]
    return ",".join(kept) or None


def _decode_formats(value: str | None) -> tuple[str, ...]:
    """The stored string -> screen formats, in menu order, unknown tokens dropped."""
    if not value:
        return ()
    stored = {part.strip().upper() for part in value.split(",")}
    return tuple(f for f in SCREEN_FORMATS if f in stored)


# active_watches is a correlated subquery, so one SELECT returns every user with its count.
# It uses the watches UNIQUE (chat_id, ...) index.
_USER_SELECT = """
SELECT u.chat_id, u.name, u.username, u.status, u.first_seen, u.last_seen, u.requested_at,
    (SELECT COUNT(*) FROM watches AS w
     WHERE w.chat_id = u.chat_id AND w.notified_at IS NULL) AS active_watches
FROM users AS u
"""


def _row_to_user(row: sqlite3.Row) -> UserRecord:
    return UserRecord(
        chat_id=row["chat_id"],
        name=row["name"],
        username=row["username"],
        status=row["status"],
        first_seen=row["first_seen"],
        last_seen=row["last_seen"],
        requested_at=row["requested_at"],
        active_watches=row["active_watches"],
    )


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
            "SELECT theatre_code, theatre_name, max_price, before_show_minutes, formats"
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
                formats=_decode_formats(r["formats"]),
            )
            for r in rows
        ]

    def set_favourite_formats(
        self, chat_id: int, provider: str, city_code: str, theatre_code: str,
        formats: Collection[str],
    ) -> bool:
        """Set or clear (empty) the screen-format filter. False if no such favourite.
        Formats outside models.SCREEN_FORMATS are dropped rather than stored."""
        return self._set_favourite_rule(
            "formats", _encode_formats(formats), chat_id, provider, city_code, theatre_code
        )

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
        self, column: str, value: int | str | None,
        chat_id: int, provider: str, city_code: str, theatre_code: str,
    ) -> bool:
        # `column` is one of three literals from the setters above, never user input.
        assert column in ("max_price", "before_show_minutes", "formats")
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

    # --- users, for the admin (schema v5) ------------------------------------------------
    # One row per chat that has used, or tried to use, the bot. Status values are
    # moviebot.access.USER_STATUSES. A chat with no row counts as "unknown".
    def touch_user(self, chat_id: int, name: str | None, username: str | None) -> UserRecord:
        """Insert (status unknown, first_seen = last_seen = now) or update last_seen, plus
        name/username when given (None keeps the stored value). Returns the row as stored."""
        now = _now()
        self._conn.execute(
            """
            INSERT INTO users (chat_id, name, username, status, first_seen, last_seen)
            VALUES (?, ?, ?, 'unknown', ?, ?)
            ON CONFLICT (chat_id) DO UPDATE SET
                name = COALESCE(excluded.name, users.name),
                username = COALESCE(excluded.username, users.username),
                last_seen = excluded.last_seen
            """,
            (chat_id, name, username, now, now),
        )
        user = self.get_user(chat_id)
        assert user is not None  # rows are never deleted
        return user

    def get_user(self, chat_id: int) -> UserRecord | None:
        row = self._conn.execute(_USER_SELECT + " WHERE u.chat_id = ?", (chat_id,)).fetchone()
        return _row_to_user(row) if row is not None else None

    def list_users(self) -> list[UserRecord]:
        """Every known chat, most recently seen first, with active_watches filled in
        (un-notified watches), in one query."""
        rows = self._conn.execute(_USER_SELECT + " ORDER BY u.last_seen DESC, u.chat_id ASC")
        return [_row_to_user(r) for r in rows]

    def set_user_status(self, chat_id: int, status: str) -> UserRecord:
        """Set status, creating the row if the chat was never seen (name/username None,
        first_seen = last_seen = now). Raises ValueError for a status not in
        access.USER_STATUSES. An existing row keeps its last_seen (the admin acted, not the
        user)."""
        if status not in USER_STATUSES:
            raise ValueError(f"unknown user status {status!r}")
        now = _now()
        self._conn.execute(
            "INSERT INTO users (chat_id, status, first_seen, last_seen) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (chat_id) DO UPDATE SET status = excluded.status",
            (chat_id, status, now, now),
        )
        user = self.get_user(chat_id)
        assert user is not None  # rows are never deleted
        return user

    def user_ids_with_status(self, status: str) -> set[int]:
        """Chats stored with this status. For "unknown" that is only chats with a row; chats
        never seen also count as unknown but aren't listed."""
        rows = self._conn.execute("SELECT chat_id FROM users WHERE status = ?", (status,))
        return {r["chat_id"] for r in rows}

    def mark_access_requested(self, chat_id: int, when: str | None = None) -> None:
        """Set requested_at (ISO-8601 UTC, default now). No-op if the chat has no row."""
        self._conn.execute(
            "UPDATE users SET requested_at = ? WHERE chat_id = ?", (when or _now(), chat_id)
        )

    # --- per-user preferences (schema v6) ---------------------------------------------------
    # Quiet hours, as minutes from midnight in the provider's local time (IST): alerts about
    # bookings opening are held until the window ends. start > end crosses midnight
    # (22:00-08:00 is (1320, 480)). A chat with no row has no quiet hours.
    def get_quiet_hours(self, chat_id: int) -> tuple[int, int] | None:
        """(start, end) in minutes from midnight, or None when this chat has no quiet hours."""
        row = self._conn.execute(
            "SELECT quiet_start, quiet_end FROM user_prefs WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if row is None or row["quiet_start"] is None or row["quiet_end"] is None:
            return None
        return row["quiet_start"], row["quiet_end"]

    def set_quiet_hours(self, chat_id: int, window: tuple[int, int] | None) -> None:
        """Set or clear (None) this chat's quiet hours. Raises ValueError unless both values
        are minutes from midnight (0-1439) and differ: equal values would be either an empty
        or an all-day window, and an all-day window would silence every alert forever."""
        start: int | None = None
        end: int | None = None
        if window is not None:
            start, end = window
            if not (0 <= start <= 1439 and 0 <= end <= 1439):
                raise ValueError("quiet hours must be minutes from midnight (0-1439)")
            if start == end:
                raise ValueError("quiet hours must not start and end at the same minute")
        self._conn.execute(
            "INSERT INTO user_prefs (chat_id, quiet_start, quiet_end, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (chat_id) DO UPDATE SET"
            " quiet_start = excluded.quiet_start, quiet_end = excluded.quiet_end,"
            " updated_at = excluded.updated_at",
            (chat_id, start, end, _now()),
        )

    # --- admin settings (schema v5) ---------------------------------------------------------
    # Plain string key/value pairs, e.g. access.ACCESS_MODE_KEY and access.SETTINGS keys.
    def get_setting(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else None

    def set_setting(self, key: str, value: str | None) -> None:
        """Upsert; None deletes the key so the .env default applies again."""
        if value is None:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return
        self._conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT (key) DO UPDATE SET"
            " value = excluded.value, updated_at = excluded.updated_at",
            (key, value, _now()),
        )

    # --- command edits by the admin (schema v5) --------------------------------------------
    def list_command_overrides(self) -> dict[str, CommandOverride]:
        """Canonical command name -> override, for every stored override."""
        rows = self._conn.execute(
            "SELECT command, alias, description, hidden, admin_only FROM command_overrides"
            " ORDER BY command"
        )
        return {
            r["command"]: CommandOverride(
                command=r["command"],
                alias=r["alias"],
                description=r["description"],
                hidden=bool(r["hidden"]),
                admin_only=bool(r["admin_only"]),
            )
            for r in rows
        }

    def set_command_override(self, override: CommandOverride) -> None:
        """Store the override for override.command, replacing any earlier one. An override with
        every field at its default (no alias, no description, not hidden, not admin-only)
        deletes the row. Validation (names, clashes) is the caller's job (moviebot.access).
        An alias already used by another command violates the UNIQUE constraint and raises
        sqlite3.IntegrityError, leaving the stored overrides unchanged."""
        o = override
        if o.alias is None and o.description is None and not o.hidden and not o.admin_only:
            self.clear_command_overrides(o.command)
            return
        self._conn.execute(
            """
            INSERT INTO command_overrides
                (command, alias, description, hidden, admin_only, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (command) DO UPDATE SET
                alias = excluded.alias,
                description = excluded.description,
                hidden = excluded.hidden,
                admin_only = excluded.admin_only,
                updated_at = excluded.updated_at
            """,
            (o.command, o.alias, o.description, int(o.hidden), int(o.admin_only), _now()),
        )

    def clear_command_overrides(self, command: str | None = None) -> int:
        """Delete the override for one command, or all of them when command is None.
        Returns the number of rows deleted."""
        if command is None:
            cur = self._conn.execute("DELETE FROM command_overrides")
        else:
            cur = self._conn.execute("DELETE FROM command_overrides WHERE command = ?", (command,))
        return cur.rowcount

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
