"""Shared low-level helpers for MemoryStore modules."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Sequence

from ..migrations import Migration

def _is_local_url(url: str) -> bool:
    """True if a peer URL points at the local host (loopback), where plain HTTP
    carries no network-exposure risk."""
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith(".localhost")


def _validate_migration_plan(migrations: Sequence[Migration]) -> None:
    """Reject an ambiguous migration plan before opening or changing a database."""
    versions = [version for version, _, _ in migrations]
    duplicates = sorted({version for version in versions if versions.count(version) > 1})
    if duplicates:
        raise RuntimeError(f"duplicate migration versions: {duplicates}")
    if versions != sorted(versions):
        raise RuntimeError("migration versions must be strictly increasing")


def _row_get(row: sqlite3.Row, key: str, default):
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _content_fingerprint(text: str) -> str:
    """Hash the FULL normalized content for exact-duplicate detection.

    Unlike context_pack's claim fingerprint (which truncates for cheap
    comparison), consolidation deletes records, so two memories that share a
    long prefix but diverge later must never collide.
    """
    normalized = re.sub(r"\W+", " ", text.casefold()).strip()
    normalized = " ".join(normalized.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _merge_priority(row: sqlite3.Row) -> tuple:
    source = json.loads(row["source"] or "{}")
    try:
        weight = float(source.get("weight", 0) or 0)
    except (TypeError, ValueError):
        weight = 0.0
    authority = 1 if (source.get("permanence") in (True, 1) and weight >= 10) else 0
    return (int(row["pinned"] or 0), authority, float(row["confidence"]), row["updated_at"], row["id"])
