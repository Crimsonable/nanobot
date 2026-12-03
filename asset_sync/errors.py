from __future__ import annotations

from contextlib import contextmanager


class AssetPlatformError(ValueError):
    """An unavailable or invalid platform asset; keep the installed copy and retry next run."""


@contextmanager
def platform_response():
    """Classify validation failures only while interpreting platform data."""
    try:
        yield
    except AssetPlatformError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AssetPlatformError(f"invalid platform response: {exc}") from exc
