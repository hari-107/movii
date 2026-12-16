# moviebot

A small Telegram bot that messages you when ticket bookings open for a movie in your city.
BookMyShow is the only provider for now; others (District, ...) plug in through
`moviebot/providers/base.py`.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. `cp .env.example .env` and set `TELEGRAM_BOT_TOKEN`.
3. `uv sync`
4. `uv run python -m moviebot`
5. Send `/start` to your bot. The bot never shows chat ids to users; it logs them instead
   (`chat 123456 (name) started the bot`, and a warning for each denied chat). Put yours in
   `ADMIN_CHAT_ID` (and `ALLOWED_CHAT_IDS` if you want to keep the bot private), then restart.

## Configuration (`.env`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | required | Token from @BotFather |
| `ADMIN_CHAT_ID` | unset | Chat that gets alerted when a provider keeps failing |
| `ALLOWED_CHAT_IDS` | empty (anyone) | Comma-separated chat ids allowed to use the bot. Others get "Sorry, this is a private bot."; their id is in the server log |
| `POLL_INTERVAL_MINUTES` | `10` | How often watched movies are checked |
| `WINDOW_CHECK_MINUTES` | `3` | How often theatres with a "N min before each show" rule are re-checked near show time |
| `DB_PATH` | `data/moviebot.db` | SQLite file |

## Commands

- `/start`, `/help`: how it works
- `/city <name>`: set your city (no argument shows the current one)
- `/watch <movie>`: search and pick a movie to watch in your city
- `/list`: your active watches
- `/remove`: stop watching a movie
- `/check`: check your watches right now
- `/addtheatre <name>`: search for a theatre in your city and add it to your favourites
- `/theatres`: your favourite theatres in your city, each with its rule, its per-movie
  budgets and [₹ Price] [⏱ Timing] [✕ Remove] buttons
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
    everything else. Tap ₹ Price, then pick the movie; "Same as theatre default" drops its own
    budget. After `/watch`, the "₹ Set budget for this movie" button does the same from the
    movie's side. Removing a watch removes its budgets.
- **Timing** (per theatre, for all movies): "when bookings open" (one alert, the default), or 15/30/45/60/90 min or 2 h
  before each show. With a per-show rule you get an alert for each show of the watched movie
  at that theatre once it is inside that window and still has tickets within your price.
  These theatres are re-checked every `WINDOW_CHECK_MINUTES`.

Changing `/city` keeps the old city's favourites; each city has its own list. Formats
(IMAX, 4DX, ...) aren't filtered.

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

## Tests

```
uv run pytest
```
