"""Who may use the bot, and which commands they see or may run.

Pure functions over plain data (no Telegram or database types), so the policy is easy to test.

The admin is config.admin_chat_id (ADMIN_CHAT_ID in .env). Admin commands are fixed: they can't
be renamed, hidden or restricted, so the admin can't lock themselves out. /start always works
for anyone allowed to use the bot and never appears in menus.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from moviebot.models import CommandOverride

# --- access ---------------------------------------------------------------------------------

ACCESS_OPEN = "open"  # anyone may use the bot, except blocked chats
ACCESS_PRIVATE = "private"  # only the admin, ALLOWED_CHAT_IDS and chats the admin allowed
ACCESS_MODE_KEY = "access_mode"  # Store.get_setting / set_setting key

USER_UNKNOWN = "unknown"
USER_ALLOWED = "allowed"
USER_BLOCKED = "blocked"
USER_STATUSES = (USER_UNKNOWN, USER_ALLOWED, USER_BLOCKED)


def access_mode(stored: str | None, env_allowed: Collection[int]) -> str:
    """The stored mode if valid; otherwise private when ALLOWED_CHAT_IDS is set, else open."""
    if stored in (ACCESS_OPEN, ACCESS_PRIVATE):
        return stored
    return ACCESS_PRIVATE if env_allowed else ACCESS_OPEN


def can_use(
    chat_id: int | None,
    *,
    admin_chat_id: int | None,
    mode: str,
    env_allowed: Collection[int],
    allowed: Collection[int],
    blocked: Collection[int],
) -> bool:
    """Whether this chat may use the bot at all.

    The admin always may. A blocked chat never may, even if it is in ALLOWED_CHAT_IDS.
    Open mode lets everyone else in; private mode only ALLOWED_CHAT_IDS and allowed chats.
    """
    if chat_id is None:
        return False
    if admin_chat_id is not None and chat_id == admin_chat_id:
        return True
    if chat_id in blocked:
        return False
    if mode == ACCESS_OPEN:
        return True
    return chat_id in env_allowed or chat_id in allowed


# --- commands -------------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandSpec:
    name: str  # canonical name; the CommandHandler is registered under it
    description: str  # default menu text
    restrictable: bool = True  # may be hidden or made admin-only


START = "start"

USER_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("city", "Set your city: /city Bengaluru"),
    CommandSpec("watch", "Watch a movie: /watch Dune"),
    CommandSpec("list", "Show what you're watching"),
    CommandSpec("remove", "Stop watching a movie"),
    CommandSpec("addtheatre", "Add a favourite theatre: /addtheatre PVR Orion"),
    CommandSpec("theatres", "Your theatres: budgets and alert timing"),
    CommandSpec("cinemas", "All theatres in your city"),
    CommandSpec("movies", "Movies showing and coming soon in your city"),
    CommandSpec("check", "Check your movies right now"),
    CommandSpec("quiet", "Quiet hours: /quiet 22:00 08:00"),
    CommandSpec("help", "How this bot works", restrictable=False),
)

ADMIN_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("admin", "Admin: overview", restrictable=False),
    CommandSpec("users", "Admin: users; allow or block them", restrictable=False),
    CommandSpec("allow", "Admin: allow a user: /allow <chat id>", restrictable=False),
    CommandSpec("deny", "Admin: block a user: /deny <chat id>", restrictable=False),
    CommandSpec("access", "Admin: /access open or /access private", restrictable=False),
    CommandSpec("commands", "Admin: hide, restrict or reset commands", restrictable=False),
    CommandSpec("rename", "Admin: rename a command: /rename watch follow", restrictable=False),
    CommandSpec("describe", "Admin: /describe watch <menu text>", restrictable=False),
    CommandSpec("settings", "Admin: how often the bot checks", restrictable=False),
)

_USER = {c.name: c for c in USER_COMMANDS}
_ADMIN = {c.name: c for c in ADMIN_COMMANDS}
RESERVED_NAMES = frozenset({START, *_USER, *_ADMIN})

# Callback-data prefix -> the user command whose feature the button belongs to. A user who may
# not run that command may not press its buttons either.
CALLBACK_OWNERS: Mapping[str, str] = {
    "c": "city",
    "w": "watch",
    "rm": "remove",
    "t": "addtheatre",
    "r": "theatres",
    "mb": "theatres",
    "wp": "watch",
    "q": "quiet",
}
# Prefixes reserved for admin buttons: au users, ac commands, as settings, ar access requests.
ADMIN_CALLBACK_PREFIXES = frozenset({"au", "ac", "as", "ar"})
ADMIN = "admin"  # callback_command() result for admin buttons

NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")
MAX_DESCRIPTION_LEN = 256  # Telegram's limit for a command description


def user_command(name: str) -> CommandSpec | None:
    return _USER.get(name)


def is_admin_command(name: str) -> bool:
    return name in _ADMIN


def _override(name: str, overrides: Mapping[str, CommandOverride]) -> CommandOverride | None:
    return overrides.get(name) if name in _USER else None


def command_name(canonical: str, overrides: Mapping[str, CommandOverride]) -> str:
    """The name users see and type: the alias if set, else the canonical name."""
    ov = _override(canonical, overrides)
    return ov.alias if ov is not None and ov.alias else canonical


def command_description(canonical: str, overrides: Mapping[str, CommandOverride]) -> str:
    ov = _override(canonical, overrides)
    if ov is not None and ov.description:
        return ov.description
    spec = _USER.get(canonical) or _ADMIN.get(canonical)
    return spec.description if spec else ""


def is_hidden(canonical: str, overrides: Mapping[str, CommandOverride]) -> bool:
    spec, ov = _USER.get(canonical), _override(canonical, overrides)
    return bool(spec and spec.restrictable and ov and ov.hidden)


def is_admin_only(canonical: str, overrides: Mapping[str, CommandOverride]) -> bool:
    """True for admin commands, and for user commands the admin restricted."""
    if canonical in _ADMIN:
        return True
    spec, ov = _USER.get(canonical), _override(canonical, overrides)
    return bool(spec and spec.restrictable and ov and ov.admin_only)


def resolve_command(typed: str, overrides: Mapping[str, CommandOverride]) -> str | None:
    """Canonical command for what was typed ("watch", "follow", "/Follow@my_bot"), or None.

    Canonical names always keep working after a rename, so old messages and habits don't break.
    """
    name = typed.strip().lstrip("/").split("@", 1)[0].lower()
    if name in RESERVED_NAMES:
        return name
    for canonical, ov in overrides.items():
        if canonical in _USER and ov.alias == name:
            return canonical
    return None


def command_allowed(canonical: str, overrides: Mapping[str, CommandOverride], *, is_admin: bool) -> bool:
    """Whether a chat that may use the bot may run this command. Unknown commands: False."""
    if is_admin:
        return canonical in RESERVED_NAMES
    if canonical == START:
        return True
    if canonical not in _USER:
        return False
    return not is_admin_only(canonical, overrides)


def callback_command(data: str | None) -> str | None:
    """The command that owns a button's callback data, ADMIN for admin buttons, else None."""
    prefix = (data or "").split(":", 1)[0]
    if prefix in ADMIN_CALLBACK_PREFIXES:
        return ADMIN
    return CALLBACK_OWNERS.get(prefix)


def callback_allowed(data: str | None, overrides: Mapping[str, CommandOverride], *, is_admin: bool) -> bool:
    """Whether this chat may press the button. Unknown prefixes are allowed: the stale-button
    handler answers them."""
    owner = callback_command(data)
    if owner is None:
        return True
    if owner == ADMIN:
        return is_admin
    return command_allowed(owner, overrides, is_admin=is_admin)


def menu(overrides: Mapping[str, CommandOverride], *, for_admin: bool) -> list[tuple[str, str]]:
    """(name, description) pairs for Telegram's command menu, in USER_COMMANDS order.

    Everyone: user commands that aren't hidden or admin-only. Admin: also the admin-only user
    commands (description prefixed with "🔒 "), then the admin commands. Hidden commands are
    left out of both.
    """
    items: list[tuple[str, str]] = []
    for spec in USER_COMMANDS:
        if is_hidden(spec.name, overrides):
            continue
        restricted = is_admin_only(spec.name, overrides)
        if restricted and not for_admin:
            continue
        desc = command_description(spec.name, overrides)
        if restricted:
            desc = "🔒 " + desc
        items.append((command_name(spec.name, overrides), desc[:MAX_DESCRIPTION_LEN]))
    if for_admin:
        items += [(spec.name, spec.description) for spec in ADMIN_COMMANDS]
    return items


def validate_alias(command: str, alias: str, overrides: Mapping[str, CommandOverride]) -> str | None:
    """Normalised new name for a user command, or None when `alias` is its canonical name
    (meaning: drop the alias). Raises ValueError with a message fit to show the admin."""
    if command not in _USER:
        raise ValueError(f"/{command} isn't a command you can rename.")
    name = alias.strip().lstrip("/").lower()
    if name == command:
        return None
    if not NAME_RE.match(name):
        raise ValueError("Command names can use only a–z, 0–9 and _, up to 32 characters.")
    if name in RESERVED_NAMES:
        raise ValueError(f"/{name} is already a command.")
    for other, ov in overrides.items():
        if other != command and ov.alias == name:
            raise ValueError(f"/{name} is already the new name of /{other}.")
    return name


def validate_description(text: str) -> str:
    """Whitespace-collapsed menu text. Raises ValueError with a message fit to show the admin."""
    desc = " ".join(text.split())
    if not desc:
        raise ValueError("The description can't be empty.")
    if len(desc) > MAX_DESCRIPTION_LEN:
        raise ValueError(f"Telegram allows at most {MAX_DESCRIPTION_LEN} characters.")
    return desc


# --- settings the admin can change from Telegram --------------------------------------------


@dataclass(frozen=True)
class SettingSpec:
    key: str  # Store.get_setting / set_setting key; same name as the Config field
    label: str
    choices: tuple[int, ...]  # buttons offered, in minutes
    low: float  # stored values outside [low, high] are ignored in favour of .env
    high: float


POLL_INTERVAL = SettingSpec(
    "poll_interval_minutes", "Check for openings every", (5, 10, 15, 20, 30, 60), 5, 120
)
WINDOW_INTERVAL = SettingSpec(
    "window_check_minutes", "Near-showtime check every", (2, 3, 5, 10), 2, 30
)
SETTINGS: tuple[SettingSpec, ...] = (POLL_INTERVAL, WINDOW_INTERVAL)


def effective_minutes(spec: SettingSpec, stored: str | None, default: float) -> float:
    """The admin's stored value if it parses and is within bounds, else the .env default."""
    if stored is not None:
        try:
            value = float(stored)
        except ValueError:
            return default
        if spec.low <= value <= spec.high:
            return value
    return default
