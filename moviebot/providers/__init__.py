from __future__ import annotations

import os

from moviebot.providers.base import Provider, ProviderBlocked, ProviderError

__all__ = ["Provider", "ProviderBlocked", "ProviderError", "build_providers"]


def build_providers(data_dir: str | os.PathLike | None = None) -> dict[str, Provider]:
    """All enabled providers keyed by Provider.name. Add District here later.

    `data_dir`: where providers may keep small caches (e.g. the last good BookMyShow city list).
    """
    from moviebot.providers.bookmyshow import REGIONS_SNAPSHOT_NAME, BookMyShowProvider

    snapshot = os.path.join(data_dir, REGIONS_SNAPSHOT_NAME) if data_dir else None
    providers: list[Provider] = [BookMyShowProvider(regions_snapshot=snapshot)]
    return {p.name: p for p in providers}
