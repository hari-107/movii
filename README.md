# moviebot

A small Telegram bot that messages you when ticket bookings open for a movie in your city.
BookMyShow is the only provider for now; others (District, ...) plug in through
`moviebot/providers/base.py`.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. `cp .env.example .env` and set `TELEGRAM_BOT_TOKEN`.
3. `uv sync`
4. `uv run python -m moviebot`
5. Send `/start` to your bot. The bot never shows users their chat id; it logs it instead
   (`chat 123456 (name) started the bot`). Put yours in `ADMIN_CHAT_ID` and restart. That
   makes you the admin (see [Admin](#admin)). Until it is set, the bot logs a warning at
   startup and admin commands are off.

## Configuration (`.env`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | required | Token from @BotFather |
| `ADMIN_CHAT_ID` | unset | The admin: runs the admin commands, approves access requests and gets alerted when a provider keeps failing |
| `ALLOWED_CHAT_IDS` | empty | Chat ids that may always use the bot in private mode (unless blocked with `/deny`). If set, the bot starts private until `/access` says otherwise |
| `POLL_INTERVAL_MINUTES` | `10` | How often watched movies are checked. `/settings` can override it |
| `WINDOW_CHECK_MINUTES` | `3` | How often theatres with a "N min before each show" rule are re-checked near show time. `/settings` can override it |
| `DB_PATH` | `data/moviebot.db` | SQLite file |

## Commands

- `/start`, `/help`: how it works
- `/city <name>`: set your city (no argument shows the current one)
- `/watch <movie>`: search and pick a movie to watch in your city
- `/list`: your active watches
- `/remove`: stop watching a movie
- `/check`: check your watches right now
- `/quiet`: quiet hours, e.g. `/quiet 22:00 08:00` or `/quiet off`
- `/addtheatre <name>`: search for a theatre in your city and add it to your favourites
- `/theatres`: your favourite theatres in your city, each with its rule, its per-movie
  budgets and [₹ Price] [⏱ Timing] [🎬 Format] [✕ Remove] buttons
- `/cinemas`: every theatre in your city (★ = favourite)
- `/movies`: now showing and coming soon in your city (👁 = you're watching it)

A watch ends after its final alert. Watching the same movie again re-arms it. A watch with
a per-show favourite (below) keeps alerting for each new show until you `/remove` it.

## Favourite theatres

Favourites are optional and set per city (up to 10). They apply to all your watches in that
city, including ones you made earlier, and changes take effect at the next check.

- **No favourites in the city:** you get one alert as soon as the movie opens at any theatre
  there, and the watch is done.
- **With favourites:** if the movie opens in the city but not at any of your theatres, you get
  one short heads-up and the bot keeps watching. When it opens at one of your theatres, you
  get the final alert listing those theatres and their show dates, and the watch is done.

Each favourite has its own rule, set from `/theatres` (or right after `/addtheatre`):

- **Price:** any price, or up to ₹100 ... ₹600. BookMyShow only tags shows with price bands
  (₹0-100, ₹101-200, ...), so a show matches if one of its bands starts at or under your
  limit: ₹200 means shows with tickets in the ₹101-200 band or cheaper. A show with no band
  information counts as a match.
  - Each theatre has a **default** budget ("All my movies"), and any movie you watch in the
    city can have its **own budget** there, e.g. Miraj up to ₹200 for one movie and ₹100 for
    everything else.
  - Once you have favourites, `/watch` asks what you'd pay for the movie you just picked and
    applies that at all of them, so a movie whose bookings are already open can't alert before
    you've said. The watch is armed either way: ignore the question and the next check just uses
    each theatre's default. To change it afterwards, or to give one theatre a different budget,
    tap ₹ Price in `/theatres` and pick the movie ("Same as theatre default" drops its own
    budget), or use the "₹ Different budget per theatre" button under the `/watch` reply.
    Removing a watch removes its budgets.
- **Timing** (per theatre, for all movies): "when bookings open" (one alert, the default), or 15/30/45/60/90 min or 2 h
  before each show. With a per-show rule you get an alert for each show of the watched movie
  at that theatre once it is inside that window and still has tickets within your price.
  These theatres are re-checked every `WINDOW_CHECK_MINUTES`.
- **Format** (per theatre, for all movies): any format (the default), or only IMAX, ATMOS,
  4DX, LASER or GOLD. Pick several and a show in any of them counts. Matched as a
  case-insensitive substring of the screen name BookMyShow reports, so ATMOS also covers
  "LASER ATMOS" and "4K DOLBY ATMOS". A show it doesn't label counts as a match, for the same
  reason a show with no price band does: a field the site stops sending must not silently
  suppress every alert.

Changing `/city` keeps the old city's favourites; each city has its own list.

## Quiet hours

`/quiet` shows your window and offers presets; `/quiet 22:00 08:00` sets one (24-hour times,
Indian time) and `/quiet off` clears it. Inside the window, alerts about bookings opening are
held and sent by the next check after it ends, so a midnight opening reaches you in the
morning. Two things are never held: per-show alerts ("45 min before each show"), because by
morning the show has started, and `/check`, because you asked just now. A watch is never
finished while it still owes a held alert.

## Admin

The chat in `ADMIN_CHAT_ID` is the admin. Only the admin sees and can run these commands
(others get "That command is only for the bot's admin."). The admin's command menu and
`/help` list them too.

- `/admin`: overview: access mode, users by status, recent access requests, the check
  intervals and where they come from, and how many commands are edited.
- `/users`: everyone who has used the bot, 8 per page, with status, active watches, last seen
  and chat id, and [Allow] [Block] [Reset] buttons. Reset forgets your choice.
- `/allow <chat id>`, `/deny <chat id>`: the same by chat id.
- `/access`, `/access open`, `/access private`: who may use the bot.
  - **Open** (default): anyone, except chats you blocked.
  - **Private**: only you, `ALLOWED_CHAT_IDS` and chats you allowed. Anyone else is told
    it's a private bot, and you get "<name> wants to use the bot." with [✓ Allow] [✕ Block]
    buttons, at most once a day per chat. Switching from open to private allows everyone who
    already used the bot and isn't blocked, so nobody is locked out by surprise.
  - Blocked chats, and in private mode chats nobody allowed, also stop getting alerts. Their
    watches and theatres are kept.
- `/commands`: every user command with its name, menu text and flags, and buttons to hide it
  (left out of menus and `/help`, still works when typed), make it 🔒 admin only (others can't
  run it or press its buttons), or reset it. [Reset all] undoes every edit.
- `/rename <command> <new name>`, e.g. `/rename watch follow`: users then see `/follow`, and
  `/watch` keeps working. `/rename follow reset` goes back.
- `/describe <command> <text>`: the command's menu text. `reset` restores the original.
- `/settings`: how often the bot checks for openings and re-checks near show time. Pick a value
  or [Use .env value]. Changes apply at once, no restart. Checking more often makes blocking
  more likely.

`/start` and `/help` can't be hidden or restricted, and admin commands can't be renamed. All
of this is stored in the database, not `.env`.

## How bookings are detected, and limitations

Every `POLL_INTERVAL_MINUTES`, the bot asks the provider whether each watched movie has any
bookable showtime in the chosen city, pausing a second or two between requests. When one
does, everyone watching it gets a message with a booking link (or the heads-up described
above, if they have favourite theatres and none of them is open yet).

- There is no official BookMyShow API. The bot uses the internal endpoints the website uses,
  which can change or block automated requests without notice.
- When the provider can't be reached or its response can't be understood, the check counts
  as failed, never as "not open". After 3 failing cycles in a row the admin gets one alert,
  and another when checks work again.
- Alerts can be up to one poll interval late. Polling more often makes blocking more likely.
- BookMyShow sits behind Cloudflare, which is much stricter with cloud servers (datacenter IP
  addresses) than with home connections. If it blocks the server, users are told so, and the
  admin's failure alert says it's a block. `/city` keeps working from a saved city list: the
  one shipped in `moviebot/providers/bookmyshow_cities.json`, plus the last live list the bot
  fetched (saved next to the database). Movie and showtime checks can't work while blocked;
  run the bot from a home connection instead. To refresh the shipped list, run
  `uv run python -m moviebot.update_cities` where BookMyShow works and commit the file.

## Tests

```
uv run pytest
```
