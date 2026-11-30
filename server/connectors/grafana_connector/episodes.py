"""Stable identities for Grafana firing episodes, independent of delivery time."""

import hashlib
from datetime import datetime, timezone
from typing import Optional


def episode_identity(fingerprint: str, starts_at: str) -> Optional[tuple[int, str, datetime]]:
    """Return a JS-safe source ID, canonical start and UTC timestamp.

    IDs use 52 bits and reserve bit 32, keeping them outside the old signed
    CRC32 range. The full fingerprint/start pair must still be checked when
    updating a conflicting row, so a hash collision cannot overwrite another alert.
    """
    if not isinstance(fingerprint, str) or not fingerprint.strip() or not isinstance(starts_at, str):
        return None
    try:
        started = datetime.fromisoformat(starts_at.strip().replace("Z", "+00:00"))
        if started.tzinfo is None or started.year == 1:
            return None
        started = started.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None
    canonical_start = started.isoformat(timespec="microseconds")
    digest = hashlib.sha256((fingerprint + "\0" + canonical_start).encode()).digest()
    source_id = (int.from_bytes(digest[:7], "big") & ((1 << 52) - 1)) | (1 << 32)
    return source_id, canonical_start, started
