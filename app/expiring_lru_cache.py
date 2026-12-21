import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from typing import Generic
from typing import TypeVar

K = TypeVar("K")
V = TypeVar("V")

LOOKUPS_PER_STATS_LOG = 1000


@dataclass(frozen=True, slots=True)
class CacheEntry(Generic[V]):
    value: V
    expires_at: float  # time.monotonic() seconds


class ExpiringLruCache(Generic[K, V]):
    """Holds at most `max_entries` values in memory, each until its own expiry.

    Storing a key when the cache is full evicts the least recently used entry.
    Every `LOOKUPS_PER_STATS_LOG` lookups, logs how many of them were hits.
    """

    def __init__(self, *, name: str, max_entries: int) -> None:
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")

        self._name = name
        self._max_entries = max_entries
        self._entries: OrderedDict[K, CacheEntry[V]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def get(self, key: K) -> CacheEntry[V] | None:
        """Returns the unexpired entry for `key`, or None on a miss."""
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at <= time.monotonic():
            del self._entries[key]
            entry = None

        if entry is None:
            self._misses += 1
        else:
            self._entries.move_to_end(key)
            self._hits += 1

        self._log_stats_if_due()
        return entry

    def set(self, key: K, value: V, *, ttl: timedelta) -> None:
        self._entries[key] = CacheEntry(
            value=value,
            expires_at=time.monotonic() + ttl.total_seconds(),
        )
        self._entries.move_to_end(key)
        if len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def _log_stats_if_due(self) -> None:
        if self._hits + self._misses < LOOKUPS_PER_STATS_LOG:
            return

        logging.info(
            "Cache lookup stats",
            extra={
                "cache": self._name,
                "hits": self._hits,
                "misses": self._misses,
                "entries": len(self._entries),
                "max_entries": self._max_entries,
            },
        )
        self._hits = 0
        self._misses = 0
