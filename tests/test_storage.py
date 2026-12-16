from __future__ import annotations

import sqlite3

import pytest

from moviebot.models import City, FavouriteTheatre, Movie, Theatre
from moviebot.storage import SCHEMA_VERSION, Store

BLR = City(code="BANG", name="Bengaluru", slug="bengaluru")
MUM = City(code="MUMBAI", name="Mumbai", slug="mumbai")
DUNE = Movie(id="ET001", title="Dune", url="https://example.test/dune", language="English")
OPP = Movie(id="ET002", title="Oppenheimer")
BAT = Movie(id="ET003", title="Batman")

BMS = "bookmyshow"

PVR = Theatre(code="PVOO", name="PVR: Orion Mall")
INOX = Theatre(code="INGM", name="INOX: Garuda Mall")
CINE = Theatre(code="CXBL", name="Cinepolis: Binnypet")


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def _set_created(store: Store, watch_id: int, created_at: str) -> None:
    store._conn.execute("UPDATE watches SET created_at = ? WHERE id = ?", (created_at, watch_id))


# --- user city -----------------------------------------------------------------------------


def test_user_city_missing_returns_none(store):
    assert store.get_user_city(1, BMS) is None


def test_set_get_and_overwrite_user_city(store):
    store.set_user_city(1, BMS, BLR)
    assert store.get_user_city(1, BMS) == BLR
    store.set_user_city(1, BMS, MUM)
    assert store.get_user_city(1, BMS) == MUM


def test_user_city_isolated_per_provider_and_user(store):
    store.set_user_city(1, BMS, BLR)
    store.set_user_city(1, "other", MUM)
    assert store.get_user_city(1, BMS) == BLR
    assert store.get_user_city(1, "other") == MUM
    assert store.get_user_city(2, BMS) is None


# --- watches -------------------------------------------------------------------------------


def test_add_watch_new_then_duplicate(store):
    w, created = store.add_watch(1, BMS, BLR, DUNE)
    assert created is True
    assert w.chat_id == 1 and w.provider == BMS
    assert w.city == BLR and w.movie == DUNE
    assert w.notified_at is None
    assert w.created_at.endswith("+00:00")
    assert store.get_watch(w.id) == w

    w2, created2 = store.add_watch(1, BMS, BLR, DUNE)
    assert created2 is False
    assert w2.id == w.id
    assert len(store.list_watches(1, include_notified=True)) == 1


def test_same_movie_different_city_or_user_is_new_watch(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, created_b = store.add_watch(1, BMS, MUM, DUNE)
    c, created_c = store.add_watch(2, BMS, BLR, DUNE)
    assert created_b and created_c
    assert len({a.id, b.id, c.id}) == 3


def test_duplicate_rearms_notified_watch_and_refreshes_movie(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.mark_notified([w.id], when="2026-01-01T00:00:00+00:00")
    assert store.get_watch(w.id).notified_at == "2026-01-01T00:00:00+00:00"

    renamed = Movie(id=DUNE.id, title="Dune: Part Two", url="https://example.test/dune2")
    w2, created = store.add_watch(1, BMS, BLR, renamed)
    assert created is False
    assert w2.id == w.id
    assert w2.notified_at is None
    assert w2.created_at == w.created_at
    assert w2.movie.title == "Dune: Part Two"
    assert w2.movie.url == "https://example.test/dune2"
    # Fields the new Movie doesn't carry keep their stored value.
    assert w2.movie.language == "English"
    assert [x.id for x in store.list_watches(1)] == [w.id]


def test_get_watch_missing(store):
    assert store.get_watch(999) is None


def test_list_watches_newest_first_and_include_notified(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(1, BMS, BLR, OPP)
    c, _ = store.add_watch(1, BMS, BLR, BAT)
    store.add_watch(2, BMS, BLR, DUNE)  # other user's watch must not appear
    _set_created(store, a.id, "2026-01-01T00:00:00+00:00")
    _set_created(store, b.id, "2026-01-03T00:00:00+00:00")
    _set_created(store, c.id, "2026-01-02T00:00:00+00:00")

    assert [w.id for w in store.list_watches(1)] == [b.id, c.id, a.id]

    store.mark_notified([c.id])
    assert [w.id for w in store.list_watches(1)] == [b.id, a.id]
    assert [w.id for w in store.list_watches(1, include_notified=True)] == [b.id, c.id, a.id]


def test_list_watches_same_timestamp_ties_break_by_id(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(1, BMS, BLR, OPP)
    _set_created(store, a.id, "2026-01-01T00:00:00+00:00")
    _set_created(store, b.id, "2026-01-01T00:00:00+00:00")
    assert [w.id for w in store.list_watches(1)] == [b.id, a.id]


def test_remove_watch_only_for_owner(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    assert store.remove_watch(2, w.id) is False
    assert store.get_watch(w.id) is not None
    assert store.remove_watch(1, w.id) is True
    assert store.get_watch(w.id) is None
    assert store.remove_watch(1, w.id) is False


# --- poller --------------------------------------------------------------------------------


def test_pending_targets_empty(store):
    assert store.pending_targets() == []


def test_pending_targets_groups_across_users_and_orders_by_oldest(store):
    u1_dune, _ = store.add_watch(1, BMS, BLR, DUNE)
    u2_opp, _ = store.add_watch(2, BMS, BLR, OPP)
    u3_dune, _ = store.add_watch(3, BMS, BLR, Movie(id=DUNE.id, title="Dune (newer title)"))
    u1_dune_mum, _ = store.add_watch(1, BMS, MUM, DUNE)
    _set_created(store, u1_dune.id, "2026-01-05T00:00:00+00:00")
    _set_created(store, u2_opp.id, "2026-01-02T00:00:00+00:00")
    _set_created(store, u3_dune.id, "2026-01-01T00:00:00+00:00")
    _set_created(store, u1_dune_mum.id, "2026-01-03T00:00:00+00:00")

    targets = store.pending_targets()
    keys = [(t.provider, t.city.code, t.movie.id) for t in targets]
    assert keys == [
        (BMS, "BANG", "ET001"),  # oldest watch 01-01 (user 3)
        (BMS, "BANG", "ET002"),  # 01-02
        (BMS, "MUMBAI", "ET001"),  # 01-03
    ]
    dune_blr = targets[0]
    assert dune_blr.watch_ids == tuple(sorted((u1_dune.id, u3_dune.id)))
    # City/Movie come from the oldest watch in the group.
    assert dune_blr.movie.title == "Dune (newer title)"
    assert dune_blr.city == BLR
    assert targets[1].watch_ids == (u2_opp.id,)


def test_pending_targets_tie_on_created_at_breaks_by_min_id(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(1, BMS, BLR, OPP)
    for w in (a, b):
        _set_created(store, w.id, "2026-01-01T00:00:00+00:00")
    assert [t.movie.id for t in store.pending_targets()] == ["ET001", "ET002"]


def test_pending_targets_excludes_notified(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(2, BMS, BLR, DUNE)
    c, _ = store.add_watch(1, BMS, BLR, OPP)
    store.mark_notified([a.id])

    targets = store.pending_targets()
    by_movie = {t.movie.id: t for t in targets}
    assert by_movie["ET001"].watch_ids == (b.id,)
    assert by_movie["ET002"].watch_ids == (c.id,)

    store.mark_notified([b.id, c.id])
    assert store.pending_targets() == []


def test_mark_notified_sets_timestamp(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(1, BMS, BLR, OPP)
    store.mark_notified([a.id])
    na = store.get_watch(a.id).notified_at
    assert na is not None and na.endswith("+00:00")
    assert store.get_watch(b.id).notified_at is None

    store.mark_notified([b.id], when="2026-02-02T02:02:02+00:00")
    assert store.get_watch(b.id).notified_at == "2026-02-02T02:02:02+00:00"


def test_mark_notified_empty_is_noop(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.mark_notified([])
    assert store.get_watch(w.id).notified_at is None


# --- file DB -------------------------------------------------------------------------------


def test_file_db_persists_across_reopen(tmp_path):
    path = tmp_path / "nested" / "dir" / "bot.db"
    s = Store(str(path))
    s.set_user_city(1, BMS, BLR)
    w, _ = s.add_watch(1, BMS, BLR, DUNE)
    s.mark_notified([w.id], when="2026-01-01T00:00:00+00:00")
    s.add_watch(1, BMS, BLR, OPP)
    s.close()

    assert path.exists()
    s2 = Store(str(path))
    try:
        assert s2.get_user_city(1, BMS) == BLR
        assert s2.get_watch(w.id).notified_at == "2026-01-01T00:00:00+00:00"
        assert [t.movie.id for t in s2.pending_targets()] == ["ET002"]
        assert s2._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert s2._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        s2.close()

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        conn.close()


# --- favourite theatres --------------------------------------------------------------------


def _codes(theatres) -> list[str]:
    return [t.code for t in theatres]


def test_favourites_empty(store):
    assert store.list_favourite_theatres(1, BMS, BLR.code) == []


def test_add_favourite_then_duplicate_refreshes_name(store):
    assert store.add_favourite_theatre(1, BMS, BLR, PVR) is True
    assert store.list_favourite_theatres(1, BMS, BLR.code) == [PVR]

    renamed = Theatre(code=PVR.code, name="PVR: Orion Mall, Rajajinagar")
    assert store.add_favourite_theatre(1, BMS, BLR, renamed) is False
    assert store.list_favourite_theatres(1, BMS, BLR.code) == [renamed]


def test_favourites_ordered_by_add_order(store):
    for t in (INOX, PVR, CINE):
        store.add_favourite_theatre(1, BMS, BLR, t)
    # Same-second inserts tie on created_at and fall back to insertion (rowid) order.
    assert _codes(store.list_favourite_theatres(1, BMS, BLR.code)) == ["INGM", "PVOO", "CXBL"]

    store._conn.execute(
        "UPDATE favourite_theatres SET created_at = '2020-01-01T00:00:00+00:00'"
        " WHERE theatre_code = 'CXBL'"
    )
    assert _codes(store.list_favourite_theatres(1, BMS, BLR.code)) == ["CXBL", "INGM", "PVOO"]


def test_favourites_scoped_per_user_provider_and_city(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(2, BMS, BLR, INOX)
    store.add_favourite_theatre(1, "other", BLR, CINE)
    store.add_favourite_theatre(1, BMS, MUM, CINE)

    assert store.list_favourite_theatres(1, BMS, BLR.code) == [PVR]
    assert store.list_favourite_theatres(2, BMS, BLR.code) == [INOX]
    assert store.list_favourite_theatres(1, "other", BLR.code) == [CINE]
    assert store.list_favourite_theatres(1, BMS, MUM.code) == [CINE]
    assert store.list_favourite_theatres(2, BMS, MUM.code) == []

    # Removing in one scope leaves the others alone.
    assert store.remove_favourite_theatre(1, BMS, MUM.code, CINE.code) is True
    assert store.list_favourite_theatres(1, "other", BLR.code) == [CINE]


def _fill_to_cap(store, chat_id=1, provider=BMS, city=BLR) -> list[Theatre]:
    theatres = [Theatre(code=f"T{i:02d}", name=f"Theatre {i}") for i in range(Store.MAX_FAVOURITE_THEATRES)]
    for t in theatres:
        assert store.add_favourite_theatre(chat_id, provider, city, t) is True
    return theatres


def test_favourite_cap(store):
    assert Store.MAX_FAVOURITE_THEATRES == 10
    theatres = _fill_to_cap(store)
    with pytest.raises(ValueError):
        store.add_favourite_theatre(1, BMS, BLR, PVR)
    assert store.list_favourite_theatres(1, BMS, BLR.code) == theatres

    # The cap is per (user, provider, city).
    assert store.add_favourite_theatre(2, BMS, BLR, PVR) is True
    assert store.add_favourite_theatre(1, BMS, MUM, PVR) is True
    assert store.add_favourite_theatre(1, "other", BLR, PVR) is True

    # Freeing a slot allows another add.
    assert store.remove_favourite_theatre(1, BMS, BLR.code, theatres[0].code) is True
    assert store.add_favourite_theatre(1, BMS, BLR, PVR) is True
    with pytest.raises(ValueError):
        store.add_favourite_theatre(1, BMS, BLR, INOX)


def test_readd_existing_favourite_at_cap_is_not_an_error(store):
    theatres = _fill_to_cap(store)
    renamed = Theatre(code=theatres[3].code, name="Renamed")
    assert store.add_favourite_theatre(1, BMS, BLR, renamed) is False
    listed = store.list_favourite_theatres(1, BMS, BLR.code)
    assert len(listed) == Store.MAX_FAVOURITE_THEATRES
    assert listed[3] == renamed


def test_remove_favourite(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, BLR, INOX)
    assert store.remove_favourite_theatre(2, BMS, BLR.code, PVR.code) is False
    assert store.remove_favourite_theatre(1, BMS, MUM.code, PVR.code) is False
    assert store.remove_favourite_theatre(1, BMS, BLR.code, PVR.code) is True
    assert store.remove_favourite_theatre(1, BMS, BLR.code, PVR.code) is False
    assert store.list_favourite_theatres(1, BMS, BLR.code) == [INOX]


# --- city_notified_at ----------------------------------------------------------------------


def test_new_watch_has_no_city_notified_at(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    assert w.city_notified_at is None


def test_mark_city_notified_keeps_watch_pending(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(2, BMS, BLR, DUNE)
    store.mark_city_notified([a.id], when="2026-03-03T03:03:03+00:00")

    wa = store.get_watch(a.id)
    assert wa.city_notified_at == "2026-03-03T03:03:03+00:00"
    assert wa.notified_at is None
    assert store.get_watch(b.id).city_notified_at is None
    # Still pending, still listed as active.
    assert store.pending_targets()[0].watch_ids == (a.id, b.id)
    assert [w.id for w in store.list_watches(1)] == [a.id]

    store.mark_city_notified([b.id])
    cb = store.get_watch(b.id).city_notified_at
    assert cb is not None and cb.endswith("+00:00")


def test_mark_city_notified_empty_is_noop(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.mark_city_notified([])
    assert store.get_watch(w.id).city_notified_at is None


def test_rearm_clears_city_notified_at(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.mark_city_notified([w.id], when="2026-01-01T00:00:00+00:00")
    store.mark_notified([w.id], when="2026-01-02T00:00:00+00:00")

    w2, created = store.add_watch(1, BMS, BLR, DUNE)
    assert created is False
    assert w2.notified_at is None
    assert w2.city_notified_at is None


def test_rearm_of_pending_watch_clears_city_notified_at(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.mark_city_notified([w.id])
    w2, _ = store.add_watch(1, BMS, BLR, DUNE)
    assert w2.city_notified_at is None


# --- pending_targets.theatres --------------------------------------------------------------


def test_pending_targets_theatres_empty_without_favourites(store):
    store.add_watch(1, BMS, BLR, DUNE)
    assert store.pending_targets()[0].theatres == ()


def test_pending_targets_theatres_union_across_users(store):
    store.add_watch(1, BMS, BLR, DUNE)
    store.add_watch(2, BMS, BLR, DUNE)
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, BLR, INOX)
    store.add_favourite_theatre(2, BMS, BLR, INOX)  # overlap is de-duplicated
    store.add_favourite_theatre(2, BMS, BLR, CINE)
    store.add_favourite_theatre(3, BMS, BLR, Theatre("XXXX", "No watch here"))

    [t] = store.pending_targets()
    assert t.theatres == ("CXBL", "INGM", "PVOO")


def test_pending_targets_theatres_scoped_to_city_and_provider(store):
    store.add_watch(1, BMS, BLR, DUNE)
    store.add_watch(1, BMS, MUM, DUNE)
    store.add_watch(2, BMS, BLR, OPP)
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, MUM, CINE)
    store.add_favourite_theatre(1, "other", BLR, INOX)

    by_key = {(t.city.code, t.movie.id): t for t in store.pending_targets()}
    assert by_key[("BANG", "ET001")].theatres == ("PVOO",)
    assert by_key[("MUMBAI", "ET001")].theatres == ("CXBL",)
    # User 2 has no favourites; user 1's don't leak into a target they're not part of.
    assert by_key[("BANG", "ET002")].theatres == ()


def test_pending_targets_theatres_ignore_notified_watches(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.add_watch(2, BMS, BLR, DUNE)
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(2, BMS, BLR, INOX)
    store.mark_notified([a.id])
    assert store.pending_targets()[0].theatres == ("INGM",)


def test_pending_targets_include_city_notified_watches_with_theatres(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.mark_city_notified([w.id])
    [t] = store.pending_targets()
    assert t.watch_ids == (w.id,)
    assert t.theatres == ("PVOO",)


def test_pending_targets_reads_favourites_live(store):
    store.add_watch(1, BMS, BLR, DUNE)
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    assert store.pending_targets()[0].theatres == ("PVOO",)
    store.remove_favourite_theatre(1, BMS, BLR.code, PVR.code)
    assert store.pending_targets()[0].theatres == ()


# --- migration -----------------------------------------------------------------------------

_V1_DDL = """
CREATE TABLE user_cities (
    chat_id     INTEGER NOT NULL,
    provider    TEXT    NOT NULL,
    city_code   TEXT    NOT NULL,
    city_name   TEXT    NOT NULL,
    city_slug   TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    PRIMARY KEY (chat_id, provider)
);
CREATE TABLE watches (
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
CREATE INDEX idx_watches_pending ON watches (notified_at, provider, city_code, movie_id);
INSERT INTO user_cities VALUES (1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', '2026-01-01T00:00:00+00:00');
INSERT INTO user_cities VALUES (2, 'bookmyshow', 'MUMBAI', 'Mumbai', 'mumbai', '2026-01-01T00:00:00+00:00');
INSERT INTO watches VALUES (7, 1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', 'ET001', 'Dune',
    'https://example.test/dune', 'English', NULL, '2026-01-01T00:00:00+00:00', NULL);
INSERT INTO watches VALUES (9, 2, 'bookmyshow', 'MUMBAI', 'Mumbai', 'mumbai', 'ET002', 'Oppenheimer',
    NULL, NULL, '2026-02-01', '2026-01-02T00:00:00+00:00', '2026-01-03T00:00:00+00:00');
PRAGMA user_version = 1;
"""


def _make_v1_db(path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_V1_DDL)
    finally:
        conn.close()


def test_migrates_v1_db_in_place(tmp_path):
    path = tmp_path / "v1.db"
    _make_v1_db(path)

    s = Store(str(path))
    try:
        assert s._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

        assert s.get_user_city(1, BMS) == BLR
        assert s.get_user_city(2, BMS) == MUM

        w7 = s.get_watch(7)
        assert w7.chat_id == 1 and w7.city == BLR
        assert w7.movie == Movie(id="ET001", title="Dune", url="https://example.test/dune", language="English")
        assert w7.created_at == "2026-01-01T00:00:00+00:00"
        assert w7.notified_at is None and w7.city_notified_at is None
        w9 = s.get_watch(9)
        assert w9.movie.release_date == "2026-02-01"
        assert w9.notified_at == "2026-01-03T00:00:00+00:00"
        assert w9.city_notified_at is None

        # New columns and tables work on the migrated DB.
        assert s.add_favourite_theatre(1, BMS, BLR, PVR) is True
        assert s.list_favourite_theatres(1, BMS, BLR.code) == [PVR]
        [t] = s.pending_targets()
        assert t.watch_ids == (7,) and t.theatres == ("PVOO",)
        s.mark_city_notified([7], when="2026-04-04T00:00:00+00:00")
        assert s.get_watch(7).city_notified_at == "2026-04-04T00:00:00+00:00"
        # New ids continue after the existing ones.
        w, created = s.add_watch(1, BMS, BLR, BAT)
        assert created and w.id > 9
    finally:
        s.close()


def test_fresh_and_migrated_schemas_match(tmp_path):
    def schema(path):
        conn = sqlite3.connect(path)
        try:
            cols = {
                table: [r[1:] for r in conn.execute(f"PRAGMA table_info({table})")]
                for table in ("user_cities", "watches", "favourite_theatres", "theatre_alerts")
            }
            idx = sorted(
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
                )
            )
            return cols, idx
        finally:
            conn.close()

    fresh, migrated = tmp_path / "fresh.db", tmp_path / "migrated.db"
    Store(str(fresh)).close()
    _make_v1_db(migrated)
    Store(str(migrated)).close()
    assert schema(fresh) == schema(migrated)
    assert "idx_favourite_theatres_city" in schema(fresh)[1]


def test_migration_is_idempotent_on_reopen(tmp_path):
    path = tmp_path / "v1.db"
    _make_v1_db(path)
    Store(str(path)).close()
    s = Store(str(path))  # already current: must not try to ALTER again
    try:
        assert s._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert s.get_watch(7) is not None
    finally:
        s.close()


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    import moviebot.storage as storage

    path = tmp_path / "v1.db"
    _make_v1_db(path)
    broken = storage._MIGRATIONS[:1] + (storage._MIGRATIONS[1] + ";\nSELECT * FROM no_such_table",)
    monkeypatch.setattr(storage, "_MIGRATIONS", broken)
    with pytest.raises(sqlite3.OperationalError):
        Store(str(path))

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        cols = [r[1] for r in conn.execute("PRAGMA table_info(watches)")]
        assert "city_notified_at" not in cols
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'favourite_theatres'"
        ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM watches").fetchone()[0] == 2
    finally:
        conn.close()


def test_newer_schema_version_is_rejected(tmp_path):
    path = tmp_path / "future.db"
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(RuntimeError):
        Store(str(path))


def test_favourites_persist_across_reopen(tmp_path):
    path = tmp_path / "bot.db"
    s = Store(str(path))
    s.add_favourite_theatre(1, BMS, BLR, INOX)
    s.add_favourite_theatre(1, BMS, BLR, PVR)
    w, _ = s.add_watch(1, BMS, BLR, DUNE)
    s.mark_city_notified([w.id], when="2026-05-05T00:00:00+00:00")
    s.close()

    s2 = Store(str(path))
    try:
        assert s2.list_favourite_theatres(1, BMS, BLR.code) == [INOX, PVR]
        assert s2.get_watch(w.id).city_notified_at == "2026-05-05T00:00:00+00:00"
        assert s2.pending_targets()[0].theatres == ("INGM", "PVOO")
    finally:
        s2.close()


# --- favourite alert rules (schema v3) -----------------------------------------------------


def _rules(store, chat_id=1, provider=BMS, city_code=BLR.code):
    return {f.theatre.code: (f.max_price, f.before_show_minutes)
            for f in store.list_favourites(chat_id, provider, city_code)}


def test_list_favourites_defaults_and_order(store):
    assert store.list_favourites(1, BMS, BLR.code) == []
    for t in (INOX, PVR, CINE):
        store.add_favourite_theatre(1, BMS, BLR, t)
    assert store.list_favourites(1, BMS, BLR.code) == [
        FavouriteTheatre(INOX), FavouriteTheatre(PVR), FavouriteTheatre(CINE)
    ]
    store._conn.execute(
        "UPDATE favourite_theatres SET created_at = '2020-01-01T00:00:00+00:00'"
        " WHERE theatre_code = 'CXBL'"
    )
    assert [f.theatre for f in store.list_favourites(1, BMS, BLR.code)] == \
        store.list_favourite_theatres(1, BMS, BLR.code) == [CINE, INOX, PVR]


def test_set_and_clear_max_price(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, BLR, INOX)
    assert store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 200) is True
    assert _rules(store) == {"PVOO": (200, None), "INGM": (None, None)}
    assert store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 1) is True
    assert _rules(store)["PVOO"] == (1, None)
    assert store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, None) is True
    assert _rules(store)["PVOO"] == (None, None)


@pytest.mark.parametrize("bad", [0, -1, -500])
def test_max_price_below_one_raises(store, bad):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 300)
    with pytest.raises(ValueError):
        store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, bad)
    assert _rules(store)["PVOO"] == (300, None)


def test_set_and_clear_before_show(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    for minutes in (1, 45, 720):
        assert store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, minutes) is True
        assert _rules(store)["PVOO"] == (None, minutes)
    assert store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, None) is True
    assert _rules(store)["PVOO"] == (None, None)


@pytest.mark.parametrize("bad", [0, -5, 721, 10_000])
def test_before_show_out_of_range_raises(store, bad):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 30)
    with pytest.raises(ValueError):
        store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, bad)
    assert _rules(store)["PVOO"] == (None, 30)


def test_setters_false_for_missing_favourite(store):
    assert store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 200) is False
    assert store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 30) is False
    assert store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, None) is False
    assert store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, None) is False
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    # Wrong user, provider or city is also "no such favourite".
    assert store.set_favourite_max_price(2, BMS, BLR.code, PVR.code, 200) is False
    assert store.set_favourite_max_price(1, "other", BLR.code, PVR.code, 200) is False
    assert store.set_favourite_before_show(1, BMS, MUM.code, PVR.code, 30) is False
    assert _rules(store) == {"PVOO": (None, None)}


def test_rules_scoped_per_user_provider_and_city(store):
    for chat_id, provider, city in ((1, BMS, BLR), (2, BMS, BLR), (1, "other", BLR), (1, BMS, MUM)):
        store.add_favourite_theatre(chat_id, provider, city, PVR)
    store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 150)
    store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 60)
    store.set_favourite_max_price(1, BMS, MUM.code, PVR.code, 500)

    assert _rules(store, 1, BMS, BLR.code) == {"PVOO": (150, 60)}
    assert _rules(store, 2, BMS, BLR.code) == {"PVOO": (None, None)}
    assert _rules(store, 1, "other", BLR.code) == {"PVOO": (None, None)}
    assert _rules(store, 1, BMS, MUM.code) == {"PVOO": (500, None)}


def test_readd_keeps_rules(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 250)
    store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 90)
    renamed = Theatre(code=PVR.code, name="PVR: Orion Mall, Rajajinagar")
    assert store.add_favourite_theatre(1, BMS, BLR, renamed) is False
    assert store.list_favourites(1, BMS, BLR.code) == [FavouriteTheatre(renamed, 250, 90)]


def test_remove_then_readd_starts_clean(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 250)
    store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 90)
    assert store.remove_favourite_theatre(1, BMS, BLR.code, PVR.code) is True
    assert store.list_favourites(1, BMS, BLR.code) == []
    assert store.add_favourite_theatre(1, BMS, BLR, PVR) is True
    assert store.list_favourites(1, BMS, BLR.code) == [FavouriteTheatre(PVR)]


# --- per-theatre alerts sent (schema v3) ---------------------------------------------------

SHOW_A = "2026-12-16T18:50:00+05:30"
SHOW_B = "2026-12-16T21:30:00+05:30"


def test_sent_theatre_alerts_empty(store):
    assert store.sent_theatre_alerts([]) == {}
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    assert store.sent_theatre_alerts([w.id]) == {}
    assert store.sent_theatre_alerts([w.id, 999]) == {}


def test_record_and_read_back_theatre_alerts(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.record_theatre_alerts(w.id, [("PVOO", "open"), ("PVOO", SHOW_A)],
                                when="2026-12-16T10:00:00+00:00")
    store.record_theatre_alerts(w.id, {("INGM", SHOW_B)})
    assert store.sent_theatre_alerts([w.id]) == {
        w.id: {("PVOO", "open"), ("PVOO", SHOW_A), ("INGM", SHOW_B)}
    }
    rows = dict(store._conn.execute(
        "SELECT show_key, sent_at FROM theatre_alerts WHERE watch_id = ?", (w.id,)
    ).fetchall())
    assert rows["open"] == rows[SHOW_A] == "2026-12-16T10:00:00+00:00"
    assert rows[SHOW_B].endswith("+00:00")


def test_record_theatre_alerts_empty_is_noop(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.record_theatre_alerts(w.id, [])
    store.record_theatre_alerts(w.id, set())
    assert store.sent_theatre_alerts([w.id]) == {}


def test_duplicate_record_is_ignored_and_keeps_first_time(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.record_theatre_alerts(w.id, [("PVOO", "open")], when="2026-01-01T00:00:00+00:00")
    store.record_theatre_alerts(w.id, [("PVOO", "open"), ("PVOO", "open"), ("PVOO", SHOW_A)],
                                when="2026-02-02T00:00:00+00:00")
    assert store.sent_theatre_alerts([w.id]) == {w.id: {("PVOO", "open"), ("PVOO", SHOW_A)}}
    assert store._conn.execute(
        "SELECT sent_at FROM theatre_alerts WHERE watch_id = ? AND show_key = 'open'", (w.id,)
    ).fetchone()[0] == "2026-01-01T00:00:00+00:00"


def test_sent_theatre_alerts_multiple_watches_one_call(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(2, BMS, BLR, DUNE)
    c, _ = store.add_watch(3, BMS, BLR, DUNE)
    d, _ = store.add_watch(4, BMS, BLR, DUNE)
    store.record_theatre_alerts(a.id, [("PVOO", "open")])
    store.record_theatre_alerts(b.id, [("PVOO", "open"), ("INGM", SHOW_A)])
    store.record_theatre_alerts(d.id, [("CXBL", SHOW_B)])  # not asked for below

    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        sent = store.sent_theatre_alerts((a.id, b.id, c.id))
    finally:
        store._conn.set_trace_callback(None)
    assert sent == {a.id: {("PVOO", "open")}, b.id: {("PVOO", "open"), ("INGM", SHOW_A)}}
    assert len(statements) == 1


def test_record_for_missing_watch_records_nothing(store):
    store.record_theatre_alerts(999, [("PVOO", "open")])
    assert store.sent_theatre_alerts([999]) == {}


def test_remove_watch_cascades_theatre_alerts(store):
    a, _ = store.add_watch(1, BMS, BLR, DUNE)
    b, _ = store.add_watch(1, BMS, BLR, OPP)
    store.record_theatre_alerts(a.id, [("PVOO", "open"), ("PVOO", SHOW_A)])
    store.record_theatre_alerts(b.id, [("PVOO", "open")])
    assert store.remove_watch(1, a.id) is True
    assert store._conn.execute(
        "SELECT COUNT(*) FROM theatre_alerts WHERE watch_id = ?", (a.id,)
    ).fetchone()[0] == 0
    assert store.sent_theatre_alerts([a.id, b.id]) == {b.id: {("PVOO", "open")}}


def test_rearm_of_notified_watch_clears_theatre_alerts(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    other, _ = store.add_watch(2, BMS, BLR, DUNE)
    store.record_theatre_alerts(w.id, [("PVOO", "open"), ("PVOO", SHOW_A)])
    store.record_theatre_alerts(other.id, [("PVOO", "open")])
    store.mark_notified([w.id])

    w2, created = store.add_watch(1, BMS, BLR, DUNE)
    assert created is False and w2.id == w.id and w2.notified_at is None
    assert store.sent_theatre_alerts([w.id, other.id]) == {other.id: {("PVOO", "open")}}


def test_rearm_of_active_watch_keeps_theatre_alerts(store):
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.record_theatre_alerts(w.id, [("PVOO", "open"), ("PVOO", SHOW_A)])
    store.mark_city_notified([w.id])
    w2, created = store.add_watch(1, BMS, BLR, DUNE)
    assert created is False and w2.id == w.id
    assert store.sent_theatre_alerts([w.id]) == {w.id: {("PVOO", "open"), ("PVOO", SHOW_A)}}


# --- migration v2 -> v3 --------------------------------------------------------------------

_V2_ROWS = """
INSERT INTO user_cities VALUES (1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', '2026-01-01T00:00:00+00:00');
INSERT INTO user_cities VALUES (2, 'bookmyshow', 'MUMBAI', 'Mumbai', 'mumbai', '2026-01-01T00:00:00+00:00');
INSERT INTO watches VALUES (7, 1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', 'ET001', 'Dune',
    'https://example.test/dune', 'English', NULL, '2026-01-01T00:00:00+00:00', NULL,
    '2026-01-04T00:00:00+00:00');
INSERT INTO watches VALUES (9, 2, 'bookmyshow', 'MUMBAI', 'Mumbai', 'mumbai', 'ET002', 'Oppenheimer',
    NULL, NULL, '2026-02-01', '2026-01-02T00:00:00+00:00', '2026-01-03T00:00:00+00:00', NULL);
INSERT INTO favourite_theatres VALUES (1, 'bookmyshow', 'BANG', 'INGM', 'INOX: Garuda Mall', '2026-01-01T00:00:00+00:00');
INSERT INTO favourite_theatres VALUES (1, 'bookmyshow', 'BANG', 'PVOO', 'PVR: Orion Mall', '2026-01-02T00:00:00+00:00');
INSERT INTO favourite_theatres VALUES (2, 'bookmyshow', 'MUMBAI', 'CXBL', 'Cinepolis: Binnypet', '2026-01-01T00:00:00+00:00');
"""


def _make_v2_db(path) -> None:
    """A v2 DB built from the real v1 + v2 migration DDL, with rows."""
    import moviebot.storage as storage

    conn = sqlite3.connect(path, isolation_level=None)
    try:
        for script in storage._MIGRATIONS[:2]:
            for stmt in script.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
        conn.executescript(_V2_ROWS)
        conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()


def _dump(path) -> dict:
    conn = sqlite3.connect(path)
    try:
        return {
            "version": conn.execute("PRAGMA user_version").fetchone()[0],
            "user_cities": conn.execute("SELECT * FROM user_cities ORDER BY 1, 2").fetchall(),
            "watches": conn.execute("SELECT * FROM watches ORDER BY id").fetchall(),
            "favourites": conn.execute(
                "SELECT * FROM favourite_theatres ORDER BY rowid").fetchall(),
            "watches_cols": [r[1] for r in conn.execute("PRAGMA table_info(watches)")],
            "favourites_cols": [r[1] for r in conn.execute("PRAGMA table_info(favourite_theatres)")],
            "tables": sorted(r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")),
        }
    finally:
        conn.close()


def test_migrates_v2_db_in_place(tmp_path):
    path = tmp_path / "v2.db"
    _make_v2_db(path)
    before = _dump(path)
    assert before["version"] == 2 and "theatre_alerts" not in before["tables"]

    s = Store(str(path))
    try:
        assert s._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        after = _dump(path)
        assert after["user_cities"] == before["user_cities"]
        assert after["watches"] == before["watches"]
        # Old favourite columns unchanged, new rule columns NULL.
        assert after["favourites_cols"] == before["favourites_cols"] + [
            "max_price", "before_show_minutes"]
        assert after["favourites"] == [row + (None, None) for row in before["favourites"]]

        assert s.get_user_city(1, BMS) == BLR
        w7 = s.get_watch(7)
        assert w7.city_notified_at == "2026-01-04T00:00:00+00:00" and w7.notified_at is None
        assert s.get_watch(9).notified_at == "2026-01-03T00:00:00+00:00"
        assert s.list_favourites(1, BMS, BLR.code) == [FavouriteTheatre(INOX), FavouriteTheatre(PVR)]
        assert s.list_favourites(2, BMS, MUM.code) == [FavouriteTheatre(CINE)]
        [t] = s.pending_targets()
        assert t.watch_ids == (7,) and t.theatres == ("INGM", "PVOO")

        # Rules and theatre_alerts work on the migrated DB, including the cascade.
        assert s.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 200) is True
        assert s.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 30) is True
        assert s.list_favourites(1, BMS, BLR.code)[1] == FavouriteTheatre(PVR, 200, 30)
        s.record_theatre_alerts(7, [("PVOO", "open"), ("PVOO", SHOW_A)])
        s.record_theatre_alerts(9, [("CXBL", "open")])
        assert s.sent_theatre_alerts([7, 9]) == {
            7: {("PVOO", "open"), ("PVOO", SHOW_A)}, 9: {("CXBL", "open")}}
        # Watch 9 was notified before the upgrade: re-adding it re-arms and clears its alerts.
        w9, created = s.add_watch(2, BMS, MUM, Movie(id="ET002", title="Oppenheimer"))
        assert created is False and w9.notified_at is None
        assert s.sent_theatre_alerts([9]) == {}
        assert s.remove_watch(1, 7) is True
        assert s.sent_theatre_alerts([7]) == {}
    finally:
        s.close()


def _full_schema(path) -> tuple:
    conn = sqlite3.connect(path)
    try:
        master = sorted(conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall(), key=lambda r: (r[0], r[1]))
        tables = [r[1] for r in master if r[0] == "table"]
        info = {t: conn.execute(f"PRAGMA table_xinfo({t})").fetchall() for t in tables}
        fks = {t: conn.execute(f"PRAGMA foreign_key_list({t})").fetchall() for t in tables}
        idx = {t: conn.execute(f"PRAGMA index_list({t})").fetchall() for t in tables}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        return master, info, fks, idx, version
    finally:
        conn.close()


def test_fresh_and_v2_migrated_schemas_identical(tmp_path):
    fresh, from_v2, from_v1 = tmp_path / "fresh.db", tmp_path / "v2.db", tmp_path / "v1.db"
    Store(str(fresh)).close()
    _make_v2_db(from_v2)
    Store(str(from_v2)).close()
    _make_v1_db(from_v1)
    Store(str(from_v1)).close()
    assert _full_schema(fresh) == _full_schema(from_v2)
    # The hand-written v1 fixture differs only in CREATE text (no IF NOT EXISTS), so compare
    # structure rather than SQL text for it.
    assert _full_schema(fresh)[1:] == _full_schema(from_v1)[1:]

    master, info, fks, _, version = _full_schema(fresh)
    assert version == SCHEMA_VERSION
    assert [c[1] for c in info["theatre_alerts"]] == [
        "watch_id", "theatre_code", "show_key", "sent_at"]
    assert [(c[1], c[3], c[5]) for c in info["theatre_alerts"]] == [
        ("watch_id", 1, 1), ("theatre_code", 1, 2), ("show_key", 1, 3), ("sent_at", 1, 0)]
    [fk] = fks["theatre_alerts"]
    assert (fk[2], fk[3], fk[4], fk[6]) == ("watches", "watch_id", "id", "CASCADE")
    assert [(c[1], c[2], c[3]) for c in info["favourite_theatres"]][-2:] == [
        ("max_price", "INTEGER", 0), ("before_show_minutes", "INTEGER", 0)]


def test_v2_reopen_after_migration_is_idempotent(tmp_path):
    path = tmp_path / "v2.db"
    _make_v2_db(path)
    Store(str(path)).close()
    once = _dump(path)
    Store(str(path)).close()
    assert _dump(path) == once


def test_failed_v3_migration_rolls_back_to_v2(tmp_path, monkeypatch):
    import moviebot.storage as storage

    path = tmp_path / "v2.db"
    _make_v2_db(path)
    before = _dump(path)
    broken = storage._MIGRATIONS[:2] + (storage._MIGRATIONS[2] + ";\nSELECT * FROM no_such_table",)
    monkeypatch.setattr(storage, "_MIGRATIONS", broken)
    with pytest.raises(sqlite3.OperationalError):
        Store(str(path))

    after = _dump(path)
    assert after == before
    assert after["version"] == 2
    assert "max_price" not in after["favourites_cols"]
    assert "theatre_alerts" not in after["tables"]


# --- per-movie budgets (schema v4) ---------------------------------------------------------


def _budgets(store, chat_id=1, provider=BMS, city_code=BLR.code):
    return {f.theatre.code: f.movie_prices
            for f in store.list_favourites(chat_id, provider, city_code)}


def _budget_rows(store) -> list[tuple]:
    return [tuple(r) for r in store._conn.execute(
        "SELECT chat_id, provider, city_code, theatre_code, movie_id, max_price"
        " FROM movie_budgets ORDER BY 1, 2, 3, 4, 5")]


def test_set_update_and_clear_movie_budget(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 100)
    assert _budgets(store) == {"PVOO": ()}

    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200) is True
    [fav] = store.list_favourites(1, BMS, BLR.code)
    assert fav == FavouriteTheatre(PVR, 100, None, ((DUNE.id, 200),))
    assert fav.price_for(DUNE.id) == 200 and fav.price_for(OPP.id) == 100

    created = store._conn.execute("SELECT created_at FROM movie_budgets").fetchone()[0]
    store._conn.execute("UPDATE movie_budgets SET created_at = '2026-01-01T00:00:00+00:00'")
    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 300) is True
    assert _budgets(store) == {"PVOO": ((DUNE.id, 300),)}
    # Update keeps created_at.
    assert created and store._conn.execute(
        "SELECT created_at FROM movie_budgets").fetchone()[0] == "2026-01-01T00:00:00+00:00"

    assert store.clear_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id) is True
    assert _budgets(store) == {"PVOO": ()}
    assert store.clear_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id) is False
    # The theatre default is untouched by budgets.
    assert store.list_favourites(1, BMS, BLR.code) == [FavouriteTheatre(PVR, 100)]


def test_none_budget_means_any_price_and_differs_from_no_row(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.set_favourite_max_price(1, BMS, BLR.code, PVR.code, 100)
    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, None) is True
    [fav] = store.list_favourites(1, BMS, BLR.code)
    assert fav.movie_prices == ((DUNE.id, None),)
    assert fav.has_movie_budget(DUNE.id) and fav.price_for(DUNE.id) is None
    assert not fav.has_movie_budget(OPP.id) and fav.price_for(OPP.id) == 100
    assert _budget_rows(store) == [(1, BMS, "BANG", "PVOO", DUNE.id, None)]

    # Price -> None and back again are plain updates of the same row.
    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, 150) is True
    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, None) is True
    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 120) is True
    assert _budgets(store) == {"PVOO": ((DUNE.id, 120), (OPP.id, None))}

    # Clearing a None budget removes the row: the default applies again.
    assert store.clear_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id) is True
    [fav] = store.list_favourites(1, BMS, BLR.code)
    assert not fav.has_movie_budget(OPP.id) and fav.price_for(OPP.id) == 100


@pytest.mark.parametrize("bad", [0, -1, -500])
def test_movie_budget_below_one_raises_before_touching_db(store, bad):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        with pytest.raises(ValueError):
            store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, bad)
        # Also raises (not False) for a favourite that doesn't exist.
        with pytest.raises(ValueError):
            store.set_movie_budget(1, BMS, BLR.code, INOX.code, DUNE.id, bad)
    finally:
        store._conn.set_trace_callback(None)
    assert statements == []
    assert _budget_rows(store) == []


def test_movie_budget_of_one_is_allowed(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    assert store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 1) is True
    assert _budgets(store) == {"PVOO": ((DUNE.id, 1),)}


def test_set_movie_budget_runs_in_one_immediate_transaction(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    finally:
        store._conn.set_trace_callback(None)
    assert statements[0] == "BEGIN IMMEDIATE" and statements[-1] == "COMMIT"
    assert statements.count("BEGIN IMMEDIATE") == 1


def test_movie_budget_false_for_missing_favourite(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    assert store.set_movie_budget(1, BMS, BLR.code, INOX.code, DUNE.id, 200) is False
    assert store.set_movie_budget(2, BMS, BLR.code, PVR.code, DUNE.id, 200) is False
    assert store.set_movie_budget(1, "other", BLR.code, PVR.code, DUNE.id, 200) is False
    assert store.set_movie_budget(1, BMS, MUM.code, PVR.code, DUNE.id, None) is False
    assert store.clear_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id) is False
    assert _budget_rows(store) == []


def test_movie_budgets_scoped_per_user_provider_city_theatre_and_movie(store):
    for chat_id, provider, city, theatre in [
        (1, BMS, BLR, PVR), (1, BMS, BLR, INOX), (2, BMS, BLR, PVR),
        (1, "other", BLR, PVR), (1, BMS, MUM, PVR),
    ]:
        store.add_favourite_theatre(chat_id, provider, city, theatre)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, 150)
    store.set_movie_budget(1, BMS, BLR.code, INOX.code, DUNE.id, 250)
    store.set_movie_budget(2, BMS, BLR.code, PVR.code, DUNE.id, 300)
    store.set_movie_budget(1, "other", BLR.code, PVR.code, DUNE.id, 350)
    store.set_movie_budget(1, BMS, MUM.code, PVR.code, DUNE.id, 400)

    assert _budgets(store, 1, BMS, BLR.code) == {
        "PVOO": ((DUNE.id, 200), (OPP.id, 150)), "INGM": ((DUNE.id, 250),)}
    assert _budgets(store, 2, BMS, BLR.code) == {"PVOO": ((DUNE.id, 300),)}
    assert _budgets(store, 1, "other", BLR.code) == {"PVOO": ((DUNE.id, 350),)}
    assert _budgets(store, 1, BMS, MUM.code) == {"PVOO": ((DUNE.id, 400),)}

    assert store.clear_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id) is True
    assert _budgets(store, 1, BMS, BLR.code) == {
        "PVOO": ((OPP.id, 150),), "INGM": ((DUNE.id, 250),)}
    assert len(_budget_rows(store)) == 5


def test_list_favourites_movie_prices_sorted_with_one_extra_query(store):
    store.add_favourite_theatre(1, BMS, BLR, INOX)
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, BLR, CINE)
    store.set_favourite_before_show(1, BMS, BLR.code, PVR.code, 45)
    # Inserted out of order; listed sorted by movie_id.
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, BAT.id, 300)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, None)
    store.set_movie_budget(1, BMS, BLR.code, INOX.code, OPP.id, 120)
    store.set_movie_budget(2, BMS, BLR.code, PVR.code, DUNE.id, 999)  # other user, ignored

    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        favs = store.list_favourites(1, BMS, BLR.code)
    finally:
        store._conn.set_trace_callback(None)
    assert favs == [
        FavouriteTheatre(INOX, movie_prices=((OPP.id, 120),)),
        FavouriteTheatre(PVR, None, 45, ((DUNE.id, 200), (OPP.id, None), (BAT.id, 300))),
        FavouriteTheatre(CINE),
    ]
    assert len(statements) == 2


def test_remove_favourite_cascades_movie_budgets(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, BLR, INOX)
    store.add_favourite_theatre(2, BMS, BLR, PVR)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, None)
    store.set_movie_budget(1, BMS, BLR.code, INOX.code, DUNE.id, 250)
    store.set_movie_budget(2, BMS, BLR.code, PVR.code, DUNE.id, 300)

    assert store.remove_favourite_theatre(1, BMS, BLR.code, PVR.code) is True
    assert _budget_rows(store) == [
        (1, BMS, "BANG", "INGM", DUNE.id, 250), (2, BMS, "BANG", "PVOO", DUNE.id, 300)]
    # Re-adding the favourite starts without the old budgets.
    assert store.add_favourite_theatre(1, BMS, BLR, PVR) is True
    assert _budgets(store) == {"INGM": ((DUNE.id, 250),), "PVOO": ()}


def test_remove_watch_drops_that_movies_budgets_for_that_user(store):
    for chat_id in (1, 2):
        store.add_favourite_theatre(chat_id, BMS, BLR, PVR)
    store.add_favourite_theatre(1, BMS, BLR, INOX)
    store.add_favourite_theatre(1, BMS, MUM, CINE)
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.add_watch(1, BMS, MUM, DUNE)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    store.set_movie_budget(1, BMS, BLR.code, INOX.code, DUNE.id, None)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, 150)  # other movie
    store.set_movie_budget(2, BMS, BLR.code, PVR.code, DUNE.id, 300)  # other user
    store.set_movie_budget(1, BMS, MUM.code, CINE.code, DUNE.id, 400)  # other city

    assert store.remove_watch(1, w.id) is True
    assert _budget_rows(store) == [
        (1, BMS, "BANG", "PVOO", OPP.id, 150),
        (1, BMS, "MUMBAI", "CXBL", DUNE.id, 400),
        (2, BMS, "BANG", "PVOO", DUNE.id, 300),
    ]
    assert store.get_watch(w.id) is None
    assert store.remove_watch(1, w.id) is False


def test_remove_watch_of_someone_else_keeps_budgets(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    store.add_favourite_theatre(2, BMS, BLR, PVR)
    w1, _ = store.add_watch(1, BMS, BLR, DUNE)
    w2, _ = store.add_watch(2, BMS, BLR, DUNE)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    store.set_movie_budget(2, BMS, BLR.code, PVR.code, DUNE.id, 300)

    # User 2 tries to remove user 1's watch, and user 1 a watch id that doesn't exist.
    assert store.remove_watch(2, w1.id) is False
    assert store.remove_watch(1, 999) is False
    assert store.get_watch(w1.id) is not None and store.get_watch(w2.id) is not None
    assert _budget_rows(store) == [
        (1, BMS, "BANG", "PVOO", DUNE.id, 200), (2, BMS, "BANG", "PVOO", DUNE.id, 300)]


def test_readd_favourite_and_rearm_watch_keep_budgets(store):
    store.add_favourite_theatre(1, BMS, BLR, PVR)
    w, _ = store.add_watch(1, BMS, BLR, DUNE)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    store.set_movie_budget(1, BMS, BLR.code, PVR.code, OPP.id, None)
    expected = {"PVOO": ((DUNE.id, 200), (OPP.id, None))}

    renamed = Theatre(code=PVR.code, name="PVR: Orion Mall, Rajajinagar")
    assert store.add_favourite_theatre(1, BMS, BLR, renamed) is False
    assert _budgets(store) == expected

    # Duplicate add of an active watch, then re-arm of a notified one.
    assert store.add_watch(1, BMS, BLR, DUNE)[1] is False
    assert _budgets(store) == expected
    store.mark_notified([w.id])
    w2, created = store.add_watch(1, BMS, BLR, DUNE)
    assert created is False and w2.id == w.id and w2.notified_at is None
    assert _budgets(store) == expected


def test_movie_budgets_persist_across_reopen(tmp_path):
    path = tmp_path / "bot.db"
    s = Store(str(path))
    s.add_favourite_theatre(1, BMS, BLR, PVR)
    s.set_movie_budget(1, BMS, BLR.code, PVR.code, DUNE.id, 200)
    s.close()
    s2 = Store(str(path))
    try:
        assert _budgets(s2) == {"PVOO": ((DUNE.id, 200),)}
        # The cascade still works on a reopened connection (foreign_keys is per connection).
        assert s2.remove_favourite_theatre(1, BMS, BLR.code, PVR.code) is True
        assert _budget_rows(s2) == []
    finally:
        s2.close()


# --- migration v3 -> v4 --------------------------------------------------------------------

_V3_ROWS = """
INSERT INTO user_cities VALUES (1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', '2026-01-01T00:00:00+00:00');
INSERT INTO user_cities VALUES (2, 'bookmyshow', 'MUMBAI', 'Mumbai', 'mumbai', '2026-01-01T00:00:00+00:00');
INSERT INTO watches VALUES (7, 1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', 'ET001', 'Dune',
    'https://example.test/dune', 'English', NULL, '2026-01-01T00:00:00+00:00', NULL,
    '2026-01-04T00:00:00+00:00');
INSERT INTO watches VALUES (8, 1, 'bookmyshow', 'BANG', 'Bengaluru', 'bengaluru', 'ET002', 'Oppenheimer',
    NULL, NULL, NULL, '2026-01-05T00:00:00+00:00', NULL, NULL);
INSERT INTO watches VALUES (9, 2, 'bookmyshow', 'MUMBAI', 'Mumbai', 'mumbai', 'ET002', 'Oppenheimer',
    NULL, NULL, '2026-02-01', '2026-01-02T00:00:00+00:00', '2026-01-03T00:00:00+00:00', NULL);
INSERT INTO favourite_theatres VALUES (1, 'bookmyshow', 'BANG', 'INGM', 'INOX: Garuda Mall',
    '2026-01-01T00:00:00+00:00', 100, NULL);
INSERT INTO favourite_theatres VALUES (1, 'bookmyshow', 'BANG', 'PVOO', 'PVR: Orion Mall',
    '2026-01-02T00:00:00+00:00', NULL, 45);
INSERT INTO favourite_theatres VALUES (2, 'bookmyshow', 'MUMBAI', 'CXBL', 'Cinepolis: Binnypet',
    '2026-01-01T00:00:00+00:00', 250, 120);
INSERT INTO theatre_alerts VALUES (7, 'INGM', 'open', '2026-01-04T00:00:00+00:00');
INSERT INTO theatre_alerts VALUES (7, 'PVOO', '2026-12-16T18:50:00+05:30', '2026-01-04T01:00:00+00:00');
INSERT INTO theatre_alerts VALUES (9, 'CXBL', 'open', '2026-01-03T00:00:00+00:00');
"""


def _make_v3_db(path) -> None:
    """A v3 DB built from the real v1 + v2 + v3 migration DDL, with rows."""
    import moviebot.storage as storage

    conn = sqlite3.connect(path, isolation_level=None)
    try:
        for script in storage._MIGRATIONS[:3]:
            for stmt in script.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
        conn.executescript(_V3_ROWS)
        conn.execute("PRAGMA user_version = 3")
    finally:
        conn.close()


def _dump_v3(path) -> dict:
    d = _dump(path)
    conn = sqlite3.connect(path)
    try:
        d["theatre_alerts"] = conn.execute("SELECT * FROM theatre_alerts ORDER BY 1, 2, 3").fetchall()
        d["schema"] = sorted(conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall())
    finally:
        conn.close()
    return d


def test_migrates_v3_db_in_place(tmp_path):
    path = tmp_path / "v3.db"
    _make_v3_db(path)
    before = _dump_v3(path)
    assert before["version"] == 3 and "movie_budgets" not in before["tables"]

    s = Store(str(path))
    try:
        assert s._conn.execute("PRAGMA user_version").fetchone()[0] == 4 == SCHEMA_VERSION
        after = _dump_v3(path)
        for k in ("user_cities", "watches", "favourites", "theatre_alerts",
                  "watches_cols", "favourites_cols"):
            assert after[k] == before[k], k
        assert after["tables"] == sorted(before["tables"] + ["movie_budgets"])
        assert s._conn.execute("SELECT COUNT(*) FROM movie_budgets").fetchone()[0] == 0

        # Rules survive and movie_prices is empty everywhere.
        assert s.list_favourites(1, BMS, BLR.code) == [
            FavouriteTheatre(INOX, 100, None), FavouriteTheatre(PVR, None, 45)]
        assert s.list_favourites(2, BMS, MUM.code) == [FavouriteTheatre(CINE, 250, 120)]
        assert all(f.movie_prices == () for c in (1, 2) for city in (BLR, MUM)
                   for f in s.list_favourites(c, BMS, city.code))
        assert s.sent_theatre_alerts([7, 9]) == {
            7: {("INGM", "open"), ("PVOO", SHOW_A)}, 9: {("CXBL", "open")}}
        assert [t.watch_ids for t in s.pending_targets()] == [(7,), (8,)]

        # Budgets work on the migrated DB: the ₹100 theatre default stays for other movies.
        assert s.set_movie_budget(1, BMS, BLR.code, INOX.code, "ET001", 200) is True
        assert s.set_movie_budget(1, BMS, BLR.code, INOX.code, "ET002", None) is True
        [inox, _] = s.list_favourites(1, BMS, BLR.code)
        assert inox.max_price == 100
        assert inox.movie_prices == (("ET001", 200), ("ET002", None))
        assert inox.price_for("ET001") == 200 and inox.price_for("ET999") == 100
        assert s.set_movie_budget(1, BMS, BLR.code, "NOPE", "ET001", 200) is False
        # remove_watch drops ET002's budget for user 1 only; the cascade works too.
        assert s.remove_watch(1, 8) is True
        assert s.list_favourites(1, BMS, BLR.code)[0].movie_prices == (("ET001", 200),)
        assert s.remove_favourite_theatre(1, BMS, BLR.code, INOX.code) is True
        assert s._conn.execute("SELECT COUNT(*) FROM movie_budgets").fetchone()[0] == 0
    finally:
        s.close()


def test_fresh_and_v3_migrated_schemas_identical(tmp_path):
    fresh, from_v3 = tmp_path / "fresh.db", tmp_path / "v3.db"
    Store(str(fresh)).close()
    _make_v3_db(from_v3)
    Store(str(from_v3)).close()
    assert _full_schema(fresh) == _full_schema(from_v3)

    _, info, fks, idx, version = _full_schema(fresh)
    assert version == 4
    assert [(c[1], c[2], c[3], c[5]) for c in info["movie_budgets"]] == [
        ("chat_id", "INTEGER", 1, 1), ("provider", "TEXT", 1, 2), ("city_code", "TEXT", 1, 3),
        ("theatre_code", "TEXT", 1, 4), ("movie_id", "TEXT", 1, 5),
        ("max_price", "INTEGER", 0, 0), ("created_at", "TEXT", 1, 0)]
    assert sorted((fk[2], fk[3], fk[4], fk[6]) for fk in fks["movie_budgets"]) == sorted([
        ("favourite_theatres", "chat_id", "chat_id", "CASCADE"),
        ("favourite_theatres", "provider", "provider", "CASCADE"),
        ("favourite_theatres", "city_code", "city_code", "CASCADE"),
        ("favourite_theatres", "theatre_code", "theatre_code", "CASCADE"),
    ])
    assert len({fk[0] for fk in fks["movie_budgets"]}) == 1  # one composite FK


def test_v3_reopen_after_migration_is_idempotent(tmp_path):
    path = tmp_path / "v3.db"
    _make_v3_db(path)
    Store(str(path)).close()
    once = _dump_v3(path)
    Store(str(path)).close()
    assert _dump_v3(path) == once


def test_failed_v4_migration_rolls_back_to_v3(tmp_path, monkeypatch):
    import moviebot.storage as storage

    path = tmp_path / "v3.db"
    _make_v3_db(path)
    before = _dump_v3(path)
    broken = storage._MIGRATIONS[:3] + (storage._MIGRATIONS[3] + ";\nSELECT * FROM no_such_table",)
    monkeypatch.setattr(storage, "_MIGRATIONS", broken)
    with pytest.raises(sqlite3.OperationalError):
        Store(str(path))

    after = _dump_v3(path)
    assert after == before
    assert after["version"] == 3
    assert "movie_budgets" not in after["tables"]
