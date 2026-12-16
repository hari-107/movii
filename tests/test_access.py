from __future__ import annotations

import pytest

from moviebot.access import (
    ACCESS_OPEN,
    ACCESS_PRIVATE,
    ADMIN,
    ADMIN_CALLBACK_PREFIXES,
    ADMIN_COMMANDS,
    CALLBACK_OWNERS,
    MAX_DESCRIPTION_LEN,
    POLL_INTERVAL,
    RESERVED_NAMES,
    START,
    USER_COMMANDS,
    WINDOW_INTERVAL,
    SettingSpec,
    access_mode,
    callback_allowed,
    callback_command,
    can_use,
    command_allowed,
    command_description,
    command_name,
    effective_minutes,
    is_admin_command,
    is_admin_only,
    is_hidden,
    menu,
    resolve_command,
    user_command,
    validate_alias,
    validate_description,
)
from moviebot.models import CommandOverride

ADMIN_ID = 1000
USER_NAMES = [c.name for c in USER_COMMANDS]
ADMIN_NAMES = [c.name for c in ADMIN_COMMANDS]
NONE: dict[str, CommandOverride] = {}


def overrides(*items: CommandOverride) -> dict[str, CommandOverride]:
    return {o.command: o for o in items}


def default_description(name: str) -> str:
    return next(c.description for c in (*USER_COMMANDS, *ADMIN_COMMANDS) if c.name == name)


# --- access_mode ------------------------------------------------------------------------------


@pytest.mark.parametrize("env_allowed", [(), (5,)])
@pytest.mark.parametrize("stored", [ACCESS_OPEN, ACCESS_PRIVATE])
def test_access_mode_valid_stored_value_wins(stored, env_allowed):
    assert access_mode(stored, env_allowed) == stored


@pytest.mark.parametrize("stored", [None, "", "public", "closed", "1"])
def test_access_mode_invalid_or_missing_falls_back_to_env(stored):
    assert access_mode(stored, ()) == ACCESS_OPEN
    assert access_mode(stored, set()) == ACCESS_OPEN
    assert access_mode(stored, (5, 6)) == ACCESS_PRIVATE
    assert access_mode(stored, frozenset({5})) == ACCESS_PRIVATE


# --- can_use ----------------------------------------------------------------------------------


def use(chat_id, *, mode=ACCESS_OPEN, admin=ADMIN_ID, env=(), allowed=(), blocked=()) -> bool:
    return can_use(chat_id, admin_chat_id=admin, mode=mode, env_allowed=env,
                   allowed=allowed, blocked=blocked)


@pytest.mark.parametrize("mode", [ACCESS_OPEN, ACCESS_PRIVATE])
def test_can_use_admin_always_passes(mode):
    assert use(ADMIN_ID, mode=mode)
    assert use(ADMIN_ID, mode=mode, blocked={ADMIN_ID})  # can't lock themselves out


@pytest.mark.parametrize("mode", [ACCESS_OPEN, ACCESS_PRIVATE])
def test_can_use_none_chat_is_refused(mode):
    assert not use(None, mode=mode)
    assert not use(None, mode=mode, admin=None)
    assert not use(None, mode=mode, env={1}, allowed={1})


@pytest.mark.parametrize("mode", [ACCESS_OPEN, ACCESS_PRIVATE])
def test_can_use_blocked_beats_allow_lists(mode):
    assert not use(7, mode=mode, blocked={7})
    assert not use(7, mode=mode, env={7}, blocked={7})
    assert not use(7, mode=mode, allowed={7}, blocked={7})


def test_can_use_open_mode_lets_everyone_else_in():
    assert use(7)
    assert use(7, env={8})
    assert use(7, blocked={8})


def test_can_use_private_mode():
    assert not use(7, mode=ACCESS_PRIVATE)
    assert use(7, mode=ACCESS_PRIVATE, env={7})
    assert use(7, mode=ACCESS_PRIVATE, allowed={7})
    assert not use(7, mode=ACCESS_PRIVATE, env={8}, allowed={9})


def test_can_use_unknown_mode_fails_closed():
    assert not use(7, mode="weird")
    assert use(7, mode="weird", allowed={7})


def test_can_use_without_admin_configured():
    assert use(ADMIN_ID, admin=None)  # open mode: just another chat
    assert not use(ADMIN_ID, admin=None, mode=ACCESS_PRIVATE)
    assert not use(ADMIN_ID, admin=None, blocked={ADMIN_ID})


# --- command tables -------------------------------------------------------------------------


def test_command_tables():
    assert START not in USER_NAMES and START not in ADMIN_NAMES
    assert not set(USER_NAMES) & set(ADMIN_NAMES)
    assert RESERVED_NAMES == {START, *USER_NAMES, *ADMIN_NAMES}
    assert all(not c.restrictable for c in ADMIN_COMMANDS)
    assert user_command("watch") is USER_COMMANDS[USER_NAMES.index("watch")]
    assert user_command("admin") is None and user_command(START) is None
    assert is_admin_command("admin") and not is_admin_command("watch")
    assert not is_admin_command(START)


# --- resolve_command ------------------------------------------------------------------------


@pytest.mark.parametrize("name", [START, *USER_NAMES, *ADMIN_NAMES])
def test_resolve_canonical_names(name):
    assert resolve_command(name, NONE) == name
    assert resolve_command(f"/{name}", NONE) == name


def test_resolve_alias_and_canonical_after_rename():
    ovs = overrides(CommandOverride("watch", alias="follow"))
    assert resolve_command("follow", ovs) == "watch"
    assert resolve_command("watch", ovs) == "watch"  # old name keeps working
    assert resolve_command("follow", NONE) is None


@pytest.mark.parametrize("typed", ["/Follow@my_bot", "  /follow  ", "FOLLOW", "/follow@", "\t/FoLLoW@x\n"])
def test_resolve_slash_mention_whitespace_and_case(typed):
    ovs = overrides(CommandOverride("watch", alias="follow"))
    assert resolve_command(typed, ovs) == "watch"


def test_resolve_canonical_with_mention_and_case():
    assert resolve_command("/Watch@my_bot", NONE) == "watch"
    assert resolve_command(" /START ", NONE) == START


@pytest.mark.parametrize("typed", ["", "/", "nope", "/nope@my_bot", "watchx", "@watch"])
def test_resolve_unknown(typed):
    assert resolve_command(typed, overrides(CommandOverride("watch", alias="follow"))) is None


def test_resolve_ignores_alias_on_admin_command():
    ovs = overrides(CommandOverride("admin", alias="boss"), CommandOverride(START, alias="go"))
    assert resolve_command("boss", ovs) is None
    assert resolve_command("go", ovs) is None
    assert resolve_command("admin", ovs) == "admin"


# --- names, descriptions, hidden, admin-only -------------------------------------------------


def test_command_name_and_description():
    ovs = overrides(
        CommandOverride("watch", alias="follow", description="Follow a movie"),
        CommandOverride("list", alias=None, description=None),
        CommandOverride("admin", alias="boss", description="Boss stuff"),
    )
    assert command_name("watch", ovs) == "follow"
    assert command_description("watch", ovs) == "Follow a movie"
    assert command_name("list", ovs) == "list"
    assert command_description("list", ovs) == default_description("list")
    # Admin commands are fixed.
    assert command_name("admin", ovs) == "admin"
    assert command_description("admin", ovs) == default_description("admin")
    assert command_description("nope", ovs) == ""


def test_hidden_and_admin_only_from_overrides():
    ovs = overrides(CommandOverride("cinemas", hidden=True), CommandOverride("movies", admin_only=True))
    assert is_hidden("cinemas", ovs) and not is_admin_only("cinemas", ovs)
    assert is_admin_only("movies", ovs) and not is_hidden("movies", ovs)
    assert not is_hidden("watch", ovs) and not is_admin_only("watch", ovs)


def test_non_restrictable_command_cannot_be_hidden_or_restricted():
    ovs = overrides(CommandOverride("help", hidden=True, admin_only=True))
    assert not is_hidden("help", ovs)
    assert not is_admin_only("help", ovs)
    assert command_allowed("help", ovs, is_admin=False)
    assert ("help", default_description("help")) in menu(ovs, for_admin=False)


def test_admin_commands_are_admin_only_and_never_hidden():
    ovs = overrides(CommandOverride("admin", hidden=True, admin_only=False))
    for name in ADMIN_NAMES:
        assert is_admin_only(name, ovs)
        assert not is_hidden(name, ovs)


def test_unknown_and_start_are_neither_hidden_nor_admin_only():
    ovs = overrides(CommandOverride(START, hidden=True, admin_only=True),
                    CommandOverride("nope", hidden=True, admin_only=True))
    for name in (START, "nope"):
        assert not is_hidden(name, ovs) and not is_admin_only(name, ovs)


# --- command_allowed ------------------------------------------------------------------------


@pytest.mark.parametrize("is_admin", [False, True])
def test_start_always_allowed(is_admin):
    ovs = overrides(CommandOverride(START, hidden=True, admin_only=True))
    assert command_allowed(START, ovs, is_admin=is_admin)


@pytest.mark.parametrize("name", USER_NAMES)
def test_user_commands_allowed_for_everyone_by_default(name):
    assert command_allowed(name, NONE, is_admin=False)
    assert command_allowed(name, NONE, is_admin=True)


@pytest.mark.parametrize("name", ADMIN_NAMES)
def test_admin_commands_for_admin_only(name):
    assert command_allowed(name, NONE, is_admin=True)
    assert not command_allowed(name, NONE, is_admin=False)


def test_restricted_command_for_admin_only():
    ovs = overrides(CommandOverride("watch", admin_only=True))
    assert not command_allowed("watch", ovs, is_admin=False)
    assert command_allowed("watch", ovs, is_admin=True)
    assert command_allowed("list", ovs, is_admin=False)


def test_hidden_command_still_runs():
    ovs = overrides(CommandOverride("watch", hidden=True))
    assert command_allowed("watch", ovs, is_admin=False)
    assert command_allowed("watch", ovs, is_admin=True)


@pytest.mark.parametrize("is_admin", [False, True])
@pytest.mark.parametrize("name", ["nope", "", "follow"])
def test_unknown_command_refused(name, is_admin):
    # Aliases must be resolved first; command_allowed takes canonical names only.
    ovs = overrides(CommandOverride("watch", alias="follow"))
    assert not command_allowed(name, ovs, is_admin=is_admin)


# --- callbacks ------------------------------------------------------------------------------


@pytest.mark.parametrize(("prefix", "owner"), sorted(CALLBACK_OWNERS.items()))
def test_callback_owner_prefixes(prefix, owner):
    assert owner in USER_NAMES
    assert callback_command(f"{prefix}:1:2") == owner
    assert callback_command(prefix) == owner  # no payload
    assert callback_allowed(f"{prefix}:1", NONE, is_admin=False)
    assert callback_allowed(f"{prefix}:1", NONE, is_admin=True)

    restricted = overrides(CommandOverride(owner, admin_only=True))
    assert not callback_allowed(f"{prefix}:1", restricted, is_admin=False)
    assert callback_allowed(f"{prefix}:1", restricted, is_admin=True)

    hidden = overrides(CommandOverride(owner, hidden=True))
    assert callback_allowed(f"{prefix}:1", hidden, is_admin=False)


@pytest.mark.parametrize("prefix", sorted(ADMIN_CALLBACK_PREFIXES))
def test_admin_callback_prefixes(prefix):
    assert prefix not in CALLBACK_OWNERS
    assert callback_command(f"{prefix}:x") == ADMIN
    assert callback_allowed(f"{prefix}:x", NONE, is_admin=True)
    assert not callback_allowed(f"{prefix}:x", NONE, is_admin=False)


@pytest.mark.parametrize("data", ["zz:1", "noop", "rmx:1", "R:1", ":1", "a:1"])
def test_unknown_callback_prefix_allowed(data):
    assert callback_command(data) is None
    assert callback_allowed(data, NONE, is_admin=False)
    assert callback_allowed(data, NONE, is_admin=True)


@pytest.mark.parametrize("data", ["", None])
def test_empty_callback_data(data):
    assert callback_command(data) is None
    assert callback_allowed(data, NONE, is_admin=False)


def test_rm_is_not_confused_with_r():
    assert callback_command("rm:5") == "remove"
    assert callback_command("r:5") == "theatres"
    no_remove = overrides(CommandOverride("remove", admin_only=True))
    assert not callback_allowed("rm:5", no_remove, is_admin=False)
    assert callback_allowed("r:5", no_remove, is_admin=False)
    no_theatres = overrides(CommandOverride("theatres", admin_only=True))
    assert callback_allowed("rm:5", no_theatres, is_admin=False)
    assert not callback_allowed("r:5", no_theatres, is_admin=False)
    assert not callback_allowed("mb:5", no_theatres, is_admin=False)


# --- menu -----------------------------------------------------------------------------------


def test_menu_defaults_and_order():
    user = menu(NONE, for_admin=False)
    assert user == [(c.name, c.description) for c in USER_COMMANDS]
    admin = menu(NONE, for_admin=True)
    assert admin == user + [(c.name, c.description) for c in ADMIN_COMMANDS]
    assert START not in [n for n, _ in admin]


def test_menu_hidden_left_out_for_both():
    ovs = overrides(CommandOverride("cinemas", hidden=True),
                    CommandOverride("movies", hidden=True, admin_only=True))
    for for_admin in (False, True):
        names = [n for n, _ in menu(ovs, for_admin=for_admin)]
        assert "cinemas" not in names and "movies" not in names


def test_menu_restricted_shown_to_admin_with_lock_only():
    ovs = overrides(CommandOverride("check", admin_only=True))
    user = dict(menu(ovs, for_admin=False))
    assert "check" not in user
    assert not any(d.startswith("🔒") for d in user.values())

    admin = menu(ovs, for_admin=True)
    names = [n for n, _ in admin]
    assert names == USER_NAMES + ADMIN_NAMES  # still in its place
    descs = dict(admin)
    assert descs["check"] == "🔒 " + default_description("check")
    assert [n for n, d in admin if d.startswith("🔒")] == ["check"]


def test_menu_admin_commands_for_admin_only():
    user_names = {n for n, _ in menu(NONE, for_admin=False)}
    assert not user_names & set(ADMIN_NAMES)
    admin = menu(NONE, for_admin=True)
    assert [n for n, _ in admin][-len(ADMIN_NAMES):] == ADMIN_NAMES


def test_menu_applies_aliases_and_descriptions():
    ovs = overrides(
        CommandOverride("watch", alias="follow", description="Follow a movie"),
        CommandOverride("list", description="What you follow"),
        CommandOverride("remove", alias="unfollow", admin_only=True),
        CommandOverride("admin", alias="boss", description="ignored"),
    )
    user = menu(ovs, for_admin=False)
    assert ("follow", "Follow a movie") in user
    assert ("list", "What you follow") in user
    assert "watch" not in dict(user) and "unfollow" not in dict(user)
    admin = dict(menu(ovs, for_admin=True))
    assert admin["unfollow"] == "🔒 " + default_description("remove")
    assert admin["admin"] == default_description("admin")
    assert "boss" not in admin


def test_menu_caps_descriptions():
    long = "x" * (MAX_DESCRIPTION_LEN + 50)
    ovs = overrides(CommandOverride("watch", description=long),
                    CommandOverride("list", description=long, admin_only=True))
    user = dict(menu(ovs, for_admin=False))
    assert user["watch"] == "x" * MAX_DESCRIPTION_LEN
    admin = dict(menu(ovs, for_admin=True))
    assert len(admin["list"]) == MAX_DESCRIPTION_LEN and admin["list"].startswith("🔒 x")
    assert all(len(d) <= MAX_DESCRIPTION_LEN for d in admin.values())


# --- validate_alias -------------------------------------------------------------------------


@pytest.mark.parametrize(("alias", "expected"), [
    ("follow", "follow"),
    ("/Follow", "follow"),
    ("  FOLLOW  ", "follow"),
    ("my_watch2", "my_watch2"),
    ("a", "a"),
    ("x" * 32, "x" * 32),
])
def test_validate_alias_valid(alias, expected):
    assert validate_alias("watch", alias, NONE) == expected


@pytest.mark.parametrize("alias", ["watch", "/watch", " WATCH ", "/Watch"])
def test_validate_alias_canonical_name_drops_alias(alias):
    ovs = overrides(CommandOverride("watch", alias="follow"))
    assert validate_alias("watch", alias, ovs) is None


@pytest.mark.parametrize("alias", ["fol-low", "fol low", "föllow", "follow!", "", "/", "@follow", "follow@bot"])
def test_validate_alias_bad_characters(alias):
    with pytest.raises(ValueError, match="a–z"):
        validate_alias("watch", alias, NONE)


def test_validate_alias_too_long():
    with pytest.raises(ValueError, match="32"):
        validate_alias("watch", "x" * 33, NONE)


@pytest.mark.parametrize("alias", [START, "list", "help", "admin", "deny", "/Settings"])
def test_validate_alias_reserved_names(alias):
    with pytest.raises(ValueError, match="already a command"):
        validate_alias("watch", alias, NONE)


def test_validate_alias_clash_with_other_commands_alias():
    ovs = overrides(CommandOverride("list", alias="follow"))
    with pytest.raises(ValueError, match="/list"):
        validate_alias("watch", "follow", ovs)
    with pytest.raises(ValueError, match="/list"):
        validate_alias("watch", "/FOLLOW", ovs)


def test_validate_alias_same_commands_own_alias():
    ovs = overrides(CommandOverride("watch", alias="follow"), CommandOverride("list", alias="mine"))
    assert validate_alias("watch", "follow", ovs) == "follow"
    assert validate_alias("watch", "track", ovs) == "track"


@pytest.mark.parametrize("command", [START, "admin", "rename", "nope", "follow", ""])
def test_validate_alias_non_user_command(command):
    with pytest.raises(ValueError, match="isn't a command you can rename"):
        validate_alias(command, "something", NONE)


# --- validate_description -------------------------------------------------------------------


def test_validate_description_collapses_whitespace():
    assert validate_description("  Follow \t a\n\n movie  ") == "Follow a movie"
    assert validate_description("ok") == "ok"


@pytest.mark.parametrize("text", ["", "   ", "\n\t "])
def test_validate_description_empty(text):
    with pytest.raises(ValueError, match="empty"):
        validate_description(text)


def test_validate_description_length():
    assert validate_description("x" * MAX_DESCRIPTION_LEN) == "x" * MAX_DESCRIPTION_LEN
    # Measured after collapsing: padding doesn't count.
    assert validate_description("  " + "x" * MAX_DESCRIPTION_LEN + "  ") == "x" * MAX_DESCRIPTION_LEN
    with pytest.raises(ValueError, match=str(MAX_DESCRIPTION_LEN)):
        validate_description("x" * (MAX_DESCRIPTION_LEN + 1))


# --- effective_minutes ----------------------------------------------------------------------

SPEC = SettingSpec("k", "Label", (5, 10), 5, 120)


def test_effective_minutes_none_uses_default():
    assert effective_minutes(SPEC, None, 15.0) == 15.0


@pytest.mark.parametrize("stored", ["", "abc", "10 min", "1,5", "ten"])
def test_effective_minutes_unparsable_uses_default(stored):
    assert effective_minutes(SPEC, stored, 15.0) == 15.0


@pytest.mark.parametrize("stored", ["4.99", "0", "-10", "120.01", "1000", "inf", "-inf", "nan"])
def test_effective_minutes_out_of_bounds_uses_default(stored):
    assert effective_minutes(SPEC, stored, 15.0) == 15.0


@pytest.mark.parametrize(("stored", "expected"), [
    ("5", 5.0), ("120", 120.0), ("5.0", 5.0), ("10", 10.0), ("7.5", 7.5), (" 30 ", 30.0),
])
def test_effective_minutes_in_bounds(stored, expected):
    value = effective_minutes(SPEC, stored, 15.0)
    assert value == expected and isinstance(value, float)


@pytest.mark.parametrize(("spec", "inside", "outside"), [
    (POLL_INTERVAL, ("5", "120"), ("4", "121")),
    (WINDOW_INTERVAL, ("2", "30"), ("1.9", "30.1")),
])
def test_effective_minutes_real_spec_boundaries(spec, inside, outside):
    for stored in inside:
        assert effective_minutes(spec, stored, 99.0) == float(stored)
    for stored in outside:
        assert effective_minutes(spec, stored, 99.0) == 99.0


def test_setting_choices_are_within_bounds():
    for spec in (POLL_INTERVAL, WINDOW_INTERVAL):
        assert all(spec.low <= c <= spec.high for c in spec.choices)
