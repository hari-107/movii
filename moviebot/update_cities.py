"""Refresh the city list shipped with the bot: `uv run python -m moviebot.update_cities`.

The bot falls back to this list when BookMyShow's live city list can't be fetched, e.g. when
Cloudflare blocks a cloud server. Run this where BookMyShow works (a home connection), then
commit moviebot/providers/bookmyshow_cities.json so every copy of the bot gets it.
"""

from __future__ import annotations

import asyncio
import sys

from moviebot.providers.base import ProviderError
from moviebot.providers.bookmyshow import (
    BUNDLED_CITIES_PATH,
    REGIONS_URL,
    BookMyShowProvider,
    parse_regions,
    write_regions,
)


async def update() -> int:
    provider = BookMyShowProvider()
    try:
        regions = parse_regions(await provider._get_json(REGIONS_URL, what="regions"))
    except ProviderError as e:
        print(f"Couldn't fetch the BookMyShow city list: {e}", file=sys.stderr)
        return 1
    finally:
        await provider.aclose()
    write_regions(BUNDLED_CITIES_PATH, regions)
    print(f"Saved {len(regions)} cities to {BUNDLED_CITIES_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(update()))
