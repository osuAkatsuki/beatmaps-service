import time
import unittest
from datetime import timedelta
from unittest.mock import patch

from app.expiring_lru_cache import LOOKUPS_PER_STATS_LOG
from app.expiring_lru_cache import ExpiringLruCache

ONE_MINUTE = timedelta(minutes=1)


class ExpiringLruCacheTestCase(unittest.TestCase):
    def test_returns_stored_value(self) -> None:
        cache: ExpiringLruCache[int, str | None] = ExpiringLruCache(
            name="test",
            max_size=10,
        )
        cache.set(1, "one", ttl=ONE_MINUTE)
        cache.set(2, None, ttl=ONE_MINUTE)

        entry = cache.get(1)
        none_entry = cache.get(2)

        assert entry is not None
        self.assertEqual(entry.value, "one")
        assert none_entry is not None
        self.assertIsNone(none_entry.value)
        self.assertIsNone(cache.get(3))

    def test_entry_expires_after_its_ttl(self) -> None:
        cache: ExpiringLruCache[int, str] = ExpiringLruCache(
            name="test",
            max_size=10,
        )
        started_at = time.monotonic()

        with patch("app.expiring_lru_cache.time") as mock_time:
            mock_time.monotonic.return_value = started_at
            cache.set(1, "one", ttl=ONE_MINUTE)

            mock_time.monotonic.return_value = started_at + 59
            self.assertIsNotNone(cache.get(1))

            mock_time.monotonic.return_value = started_at + 60
            self.assertIsNone(cache.get(1))

    def test_holds_at_most_max_size_entries(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=3)

        for key in range(10):
            cache.set(key, key, ttl=ONE_MINUTE)

        self.assertEqual(
            [key for key in range(10) if cache.get(key) is not None],
            [7, 8, 9],
        )

    def test_evicts_least_recently_used_entry(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=2)
        cache.set(1, 1, ttl=ONE_MINUTE)
        cache.set(2, 2, ttl=ONE_MINUTE)

        cache.get(1)
        cache.set(3, 3, ttl=ONE_MINUTE)

        self.assertIsNotNone(cache.get(1))
        self.assertIsNone(cache.get(2))
        self.assertIsNotNone(cache.get(3))

    def test_overwriting_a_key_keeps_one_entry(self) -> None:
        cache: ExpiringLruCache[int, str] = ExpiringLruCache(name="test", max_size=2)
        cache.set(1, "old", ttl=ONE_MINUTE)
        cache.set(1, "new", ttl=ONE_MINUTE)
        cache.set(2, "two", ttl=ONE_MINUTE)

        entry = cache.get(1)

        assert entry is not None
        self.assertEqual(entry.value, "new")
        self.assertIsNotNone(cache.get(2))

    def test_sizes_of_entries_add_up_to_at_most_max_size(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=5)
        cache.set(1, 1, ttl=ONE_MINUTE, size=2)
        cache.set(2, 2, ttl=ONE_MINUTE, size=2)
        cache.set(3, 3, ttl=ONE_MINUTE)

        cache.set(4, 4, ttl=ONE_MINUTE, size=3)

        self.assertEqual(
            [key for key in range(1, 5) if cache.get(key) is not None],
            [3, 4],
        )

    def test_overwriting_a_key_frees_its_old_size(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=3)
        cache.set(1, 1, ttl=ONE_MINUTE, size=3)
        cache.set(1, 1, ttl=ONE_MINUTE, size=1)

        cache.set(2, 2, ttl=ONE_MINUTE, size=2)

        self.assertIsNotNone(cache.get(1))
        self.assertIsNotNone(cache.get(2))

    def test_expired_entry_frees_its_size(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=3)
        started_at = time.monotonic()

        with patch("app.expiring_lru_cache.time") as mock_time:
            mock_time.monotonic.return_value = started_at
            cache.set(1, 1, ttl=ONE_MINUTE, size=2)
            cache.set(2, 2, ttl=2 * ONE_MINUTE)

            mock_time.monotonic.return_value = started_at + 60
            self.assertIsNone(cache.get(1))
            cache.set(3, 3, ttl=ONE_MINUTE, size=2)

            self.assertIsNotNone(cache.get(2))
            self.assertIsNotNone(cache.get(3))

    def test_rejects_entries_larger_than_the_cache(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=3)

        for size in (0, 4):
            with self.subTest(size=size), self.assertRaises(ValueError):
                cache.set(1, 1, ttl=ONE_MINUTE, size=size)

    def test_rejects_non_positive_max_size(self) -> None:
        with self.assertRaises(ValueError):
            ExpiringLruCache[int, int](name="test", max_size=0)

    def test_logs_hits_and_misses_once_per_stats_interval(self) -> None:
        cache: ExpiringLruCache[int, int] = ExpiringLruCache(name="test", max_size=2)
        cache.set(1, 1, ttl=ONE_MINUTE)

        with self.assertLogs(level="INFO") as logs:
            for lookup in range(2 * LOOKUPS_PER_STATS_LOG):
                cache.get(1 if lookup % 4 else 2)

        self.assertEqual(len(logs.records), 2)
        for record in logs.records:
            self.assertEqual(record.getMessage(), "Cache lookup stats")
            self.assertEqual(record.cache, "test")
            self.assertEqual(record.hits, LOOKUPS_PER_STATS_LOG * 3 // 4)
            self.assertEqual(record.misses, LOOKUPS_PER_STATS_LOG // 4)


if __name__ == "__main__":
    unittest.main()
