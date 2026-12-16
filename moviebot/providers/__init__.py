from __future__ import annotations

from moviebot.providers.base import Provider, ProviderError

__all__ = ["Provider", "ProviderError", "build_providers"]


def build_providers() -> dict[str, Provider]:
    """All enabled providers keyed by Provider.name. Add District here later."""
    from moviebot.providers.bookmyshow import BookMyShowProvider

    providers: list[Provider] = [BookMyShowProvider()]
    return {p.name: p for p in providers}
