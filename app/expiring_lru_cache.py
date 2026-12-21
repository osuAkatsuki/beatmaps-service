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
    size: int

    def time_left(self) -> timedelta:
        return timedelta(seconds=self.expires_at - time.monotonic())


class ExpiringLruCache(Generic[K, V]):
    """Holds values in memory, each until its own expiry, up to a total size.

    Each value is stored with a size (1 unless the caller says otherwise, such as
    the number of items in it); the sizes of all entries add up to at most
    `max_size`. Storing a value evicts least recently used entries until it fits.
    Every `LOOKUPS_PER_STATS_LOG` lookups, logs how many of them were hits.
    """

    def __init__(self, *, name: str, max_size: int) -> None:
        if max_size <= 0:
            raise ValueError("max_size must be positive")

        self._name = name
        self._max_size = max_size
        self._entries: OrderedDict[K, CacheEntry[V]] = OrderedDict()
        self._total_size = 0
        self._hits = 0
        self._misses = 0

    def get(self, key: K) -> CacheEntry[V] | None:
        """Returns the unexpired entry for `key`, or None on a miss."""
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at <= time.monotonic():
            self._remove(key)
            entry = None

        if entry is None:
            self._misses += 1
        else:
            self._entries.move_to_end(key)
            self._hits += 1

        self._log_stats_if_due()
        return entry

    def set(self, key: K, value: V, *, ttl: timedelta, size: int = 1) -> None:
        if not 0 < size <= self._max_size:
            raise ValueError(f"size must be between 1 and {self._max_size}")

        self._remove(key)
        self._entries[key] = CacheEntry(
            value=value,
            expires_at=time.monotonic() + ttl.total_seconds(),
            size=size,
        )
        self._total_size += size
        while self._total_size > self._max_size:
            _, evicted = self._entries.popitem(last=False)
            self._total_size -= evicted.size

    def _remove(self, key: K) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._total_size -= entry.size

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
                "size": self._total_size,
                "max_size": self._max_size,
            },
        )
        self._hits = 0
        self._misses = 0
