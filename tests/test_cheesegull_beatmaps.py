import os
import time
import unittest
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "8081")
os.environ.setdefault("CODE_HOTRELOAD", "false")
os.environ.setdefault("OSU_API_V2_CLIENT_ID", "test")
os.environ.setdefault("OSU_API_V2_CLIENT_SECRET", "test")
os.environ.setdefault("OSU_API_V1_API_KEYS_POOL", "test")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASS", "test")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "3306")
os.environ.setdefault("DB_NAME", "test")
os.environ.setdefault("REDIS_HOST", "127.0.0.1")
os.environ.setdefault("REDIS_PORT", "6379")
os.environ.setdefault("REDIS_DB", "0")
os.environ.setdefault("REDIS_USER", "default")
os.environ.setdefault("REDIS_PASS", "")
os.environ.setdefault("OSU_FILES_DIR", "/nonexistent")
os.environ.setdefault("DISCORD_BEATMAP_UPDATES_WEBHOOK_URL", "test")
os.environ.setdefault("MINO_INCREASED_RATELIMIT_KEY", "test")
os.environ.setdefault("OSU_DIRECT_INCREASED_RATELIMIT_KEY", "test")

from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.adapters.osu_api_v2.models import BeatmapExtended
from app.adapters.osu_api_v2.models import BeatmapsetExtended
from app.common_models import CheesegullBeatmap
from app.common_models import CheesegullBeatmapset
from app.expiring_lru_cache import ExpiringLruCache
from app.usecases import akatsuki_beatmaps
from app.usecases import cheesegull_beatmaps
from app.usecases.beatmap_measurements import Measurements
from tests.test_osu_file_cache import make_osu_api_beatmap

OSU_API_RANKED = 1
TTL_BY_OSU_API_STATUS = {
    -2: timedelta(hours=1),  # graveyard
    -1: timedelta(hours=1),  # wip
    0: timedelta(hours=1),  # pending
    1: timedelta(days=30),  # ranked
    2: timedelta(days=30),  # approved
    3: timedelta(minutes=15),  # qualified
    4: timedelta(days=30),  # loved
}

OSU_API_STATUS_NAMES = {
    -2: "graveyard",
    -1: "wip",
    0: "pending",
    1: "ranked",
    2: "approved",
    3: "qualified",
    4: "loved",
}


def osu_api_beatmap_data(
    beatmap_id: int,
    *,
    beatmapset_id: int,
    ranked: int,
) -> dict[str, Any]:
    return {
        "beatmapset_id": beatmapset_id,
        "difficulty_rating": 5.5,
        "id": beatmap_id,
        "mode": "osu",
        "status": OSU_API_STATUS_NAMES.get(ranked, "unknown"),
        "total_length": 120,
        "user_id": 2,
        "version": f"Difficulty {beatmap_id}",
        "checksum": f"{beatmap_id:032x}",
        "max_combo": 1000,
        "bpm": 180.0,
        "accuracy": 8.0,
        "ar": 9.0,
        "convert": False,
        "count_circles": 500,
        "count_sliders": 200,
        "count_spinners": 1,
        "cs": 4.0,
        "deleted_at": None,
        "drain": 6.0,
        "hit_length": 110,
        "is_scoreable": True,
        "last_updated": "2024-01-01T00:00:00Z",
        "mode_int": 0,
        "passcount": 10,
        "playcount": 100,
        "ranked": ranked,
        "url": f"https://osu.ppy.sh/beatmaps/{beatmap_id}",
    }


def osu_api_beatmapset_data(
    beatmapset_id: int,
    *,
    beatmap_ids: list[int],
    ranked: int,
) -> dict[str, Any]:
    cover_url = "https://assets.ppy.sh/beatmaps/1/covers/cover.jpg"
    return {
        "artist": "Artist",
        "artist_unicode": "Artist",
        "covers": {
            "cover": cover_url,
            "cover@2x": cover_url,
            "card": cover_url,
            "card@2x": cover_url,
            "list": cover_url,
            "list@2x": cover_url,
            "slimcover": cover_url,
            "slimcover@2x": cover_url,
        },
        "creator": "Mapper",
        "favourite_count": 50,
        "hype": None,
        "id": beatmapset_id,
        "nsfw": False,
        "offset": 0,
        "play_count": 1000,
        "preview_url": "//b.ppy.sh/preview/1.mp3",
        "source": "",
        "spotlight": False,
        "status": OSU_API_STATUS_NAMES.get(ranked, "unknown"),
        "title": "Title",
        "title_unicode": "Title",
        "user_id": 2,
        "video": False,
        "bpm": 180.0,
        "can_be_hyped": False,
        "deleted_at": None,
        "discussion_enabled": True,
        "discussion_locked": False,
        "is_scoreable": True,
        "last_updated": "2024-01-01T00:00:00Z",
        "legacy_thread_url": None,
        "nominations_summary": {
            "current": 2,
            "required_meta": {"main_ruleset": 2, "non_main_ruleset": 1},
        },
        "ranked": ranked,
        "ranked_date": "2024-01-02T00:00:00Z",
        "storyboard": False,
        "submitted_date": "2023-12-01T00:00:00Z",
        "tags": "some tags",
        "availability": {"download_disabled": False, "more_information": None},
        "beatmaps": [
            osu_api_beatmap_data(
                beatmap_id,
                beatmapset_id=beatmapset_id,
                ranked=ranked,
            )
            for beatmap_id in beatmap_ids
        ],
        "pack_tags": [],
        "track_id": None,
    }


def osu_api_beatmap(
    beatmap_id: int,
    *,
    beatmapset_id: int = 1,
    ranked: int = OSU_API_RANKED,
) -> BeatmapExtended:
    return BeatmapExtended.model_validate(
        osu_api_beatmap_data(beatmap_id, beatmapset_id=beatmapset_id, ranked=ranked),
    )


def osu_api_beatmapset(
    beatmapset_id: int,
    *,
    beatmap_ids: list[int],
    ranked: int = OSU_API_RANKED,
) -> BeatmapsetExtended:
    return BeatmapsetExtended.model_validate(
        osu_api_beatmapset_data(
            beatmapset_id,
            beatmap_ids=beatmap_ids,
            ranked=ranked,
        ),
    )


async def fetch_beatmap(beatmap_id: int) -> CheesegullBeatmap | None:
    return await cheesegull_beatmaps.fetch_one_cheesegull_beatmap(
        beatmap_id,
        client_ip_address=None,
        client_user_agent=None,
    )


async def fetch_beatmapset(beatmapset_id: int) -> CheesegullBeatmapset | None:
    return await cheesegull_beatmaps.fetch_one_cheesegull_beatmapset(
        beatmapset_id,
        client_ip_address=None,
        client_user_agent=None,
    )


class CheesegullBeatmapsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for cache_name in ("cheesegull_beatmaps_cache", "cheesegull_beatmapsets_cache"):
            cache_patch = patch.object(
                cheesegull_beatmaps,
                cache_name,
                ExpiringLruCache(name=cache_name, max_size=100),
            )
            cache_patch.start()
            self.addCleanup(cache_patch.stop)

        # Neither we nor Nekoha have anything unless a test says so.
        self.our_beatmap = self.patch_lookup(
            cheesegull_beatmaps.akatsuki_beatmaps,
            "fetch_complete_beatmap",
        )
        self.our_beatmapset = self.patch_lookup(
            cheesegull_beatmaps.akatsuki_beatmaps,
            "fetch_complete_beatmapset",
        )
        self.our_stars = self.patch_lookup(
            cheesegull_beatmaps.beatmap_stars,
            "fetch_many",
        )
        self.our_stars.return_value = {}
        save_patch = patch.object(
            cheesegull_beatmaps.akatsuki_beatmaps,
            "save_beatmapset_in_background",
        )
        self.save_in_background = save_patch.start()
        self.addCleanup(save_patch.stop)
        self.nekoha_beatmap = self.patch_lookup(
            cheesegull_beatmaps.nekoha,
            "fetch_beatmap",
        )
        self.nekoha_beatmapset = self.patch_lookup(
            cheesegull_beatmaps.nekoha,
            "fetch_beatmapset",
        )

    def patch_lookup(self, target: object, name: str) -> AsyncMock:
        patcher = patch.object(target, name, AsyncMock(return_value=None))
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_nobody_is_asked_about_what_we_have(self) -> None:
        osu_api_beatmap = make_osu_api_beatmap("a" * 32)
        osu_api_beatmap.bpm = 180.5
        beatmap = akatsuki_beatmaps._parse_akatsuki_beatmap_from_osu_api_v1_response(
            osu_api_beatmap,
            measurements=Measurements(max_combo=299, hit_length=118, total_length=128),
        )
        self.our_beatmap.return_value = beatmap
        self.our_beatmapset.return_value = [beatmap]
        self.our_stars.return_value = {1: 5.25}

        found_beatmap = await fetch_beatmap(1)
        found_beatmapset = await fetch_beatmapset(1)

        assert found_beatmap is not None and found_beatmapset is not None
        self.assertEqual(found_beatmapset.ChildrenBeatmaps, [found_beatmap])
        self.assertEqual(found_beatmap.DiffName, "Insane")
        self.assertEqual(found_beatmap.BPM, 180.5)
        self.assertEqual(found_beatmap.DifficultyRating, 5.25)
        self.assertEqual(found_beatmap.MaxCombo, 299)
        self.assertEqual(found_beatmapset.RankedStatus, 1)
        self.assertEqual(found_beatmapset.ApprovedDate, osu_api_beatmap.approved_date)
        self.nekoha_beatmap.assert_not_awaited()
        self.nekoha_beatmapset.assert_not_awaited()
        self.save_in_background.assert_not_called()

    async def test_beatmaps_without_stars_come_from_osu_and_are_saved(self) -> None:
        beatmap = akatsuki_beatmaps._parse_akatsuki_beatmap_from_osu_api_v1_response(
            make_osu_api_beatmap("a" * 32),
            measurements=Measurements(max_combo=299, hit_length=118, total_length=128),
        )
        self.our_beatmap.return_value = beatmap
        self.our_beatmapset.return_value = [beatmap]
        self.nekoha_beatmap.return_value = osu_api_beatmap(1)
        self.nekoha_beatmapset.return_value = osu_api_beatmapset(1, beatmap_ids=[1])

        self.assertIsNotNone(await fetch_beatmap(1))
        self.save_in_background.assert_called_once()
        self.assertIsNotNone(await fetch_beatmapset(1))
        self.assertEqual(self.save_in_background.call_count, 2)

    async def test_a_set_that_we_do_not_have_is_saved_once(self) -> None:
        self.nekoha_beatmapset.return_value = osu_api_beatmapset(7, beatmap_ids=[10])
        for _ in range(2):
            await fetch_beatmapset(7)
        self.save_in_background.assert_called_once_with(7)

    async def test_osu_is_not_asked_about_settled_beatmaps_that_nekoha_has(
        self,
    ) -> None:
        get_beatmap = self.patch_lookup(cheesegull_beatmaps.osu_api_v2, "get_beatmap")
        get_beatmapset = self.patch_lookup(
            cheesegull_beatmaps.osu_api_v2,
            "get_beatmapset",
        )
        for status in (-2, 1, 2, 4):
            with self.subTest(status=OSU_API_STATUS_NAMES[status]):
                set_id, beatmap_id = 100 + status, 1000 + status
                self.nekoha_beatmap.return_value = osu_api_beatmap(
                    beatmap_id,
                    ranked=status,
                )
                self.nekoha_beatmapset.return_value = osu_api_beatmapset(
                    set_id,
                    beatmap_ids=[beatmap_id],
                    ranked=status,
                )
                beatmap = await fetch_beatmap(beatmap_id)
                beatmapset = await fetch_beatmapset(set_id)

                assert beatmap is not None and beatmapset is not None
                self.assertEqual(beatmap.BeatmapID, beatmap_id)
                self.assertEqual(beatmapset.RankedStatus, status)
        get_beatmap.assert_not_awaited()
        get_beatmapset.assert_not_awaited()

    async def test_osu_is_asked_about_beatmaps_that_still_change(self) -> None:
        get_beatmap = self.patch_lookup(cheesegull_beatmaps.osu_api_v2, "get_beatmap")
        get_beatmapset = self.patch_lookup(
            cheesegull_beatmaps.osu_api_v2,
            "get_beatmapset",
        )
        for status in (-1, 0, 3):
            with self.subTest(status=OSU_API_STATUS_NAMES[status]):
                set_id, beatmap_id = 100 + status, 1000 + status
                self.nekoha_beatmap.return_value = osu_api_beatmap(
                    beatmap_id,
                    ranked=status,
                )
                self.nekoha_beatmapset.return_value = osu_api_beatmapset(
                    set_id,
                    beatmap_ids=[beatmap_id],
                    ranked=status,
                )
                get_beatmap.return_value = osu_api_beatmap(beatmap_id)
                get_beatmapset.return_value = osu_api_beatmapset(
                    set_id,
                    beatmap_ids=[beatmap_id, 5],
                )
                await fetch_beatmap(beatmap_id)
                beatmapset = await fetch_beatmapset(set_id)

                get_beatmap.assert_awaited_with(beatmap_id)
                assert beatmapset is not None
                self.assertEqual(len(beatmapset.ChildrenBeatmaps), 2)

    async def test_nekohas_copy_is_served_while_osu_cannot_be_asked(self) -> None:
        self.nekoha_beatmap.return_value = osu_api_beatmap(10, ranked=0)
        self.nekoha_beatmapset.return_value = osu_api_beatmapset(
            1,
            beatmap_ids=[10],
            ranked=0,
        )
        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(side_effect=OsuApiBackoffError),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(side_effect=OsuApiBackoffError),
            ),
        ):
            beatmap = await fetch_beatmap(10)
            beatmapset = await fetch_beatmapset(1)

        assert beatmap is not None and beatmapset is not None
        self.assertEqual(beatmapset.ChildrenBeatmaps, [beatmap])

    async def test_beatmap_backoff_does_not_fallback_to_mirrors(self) -> None:
        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(side_effect=OsuApiBackoffError),
            ),
            patch.object(
                cheesegull_beatmaps.osu_mirrors,
                "fetch_one_cheesegull_beatmap",
                AsyncMock(),
            ) as mirror_fetch,
        ):
            result = await cheesegull_beatmaps.fetch_one_cheesegull_beatmap(
                1,
                client_ip_address=None,
                client_user_agent=None,
            )

        self.assertIsNone(result)
        mirror_fetch.assert_not_awaited()

    async def test_beatmapset_backoff_does_not_fallback_to_mirrors(self) -> None:
        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(side_effect=OsuApiBackoffError),
            ),
            patch.object(
                cheesegull_beatmaps.osu_mirrors,
                "fetch_one_cheesegull_beatmapset",
                AsyncMock(),
            ) as mirror_fetch,
        ):
            result = await cheesegull_beatmaps.fetch_one_cheesegull_beatmapset(
                1,
                client_ip_address=None,
                client_user_agent=None,
            )

        self.assertIsNone(result)
        mirror_fetch.assert_not_awaited()

    async def test_repeat_beatmap_lookup_makes_no_second_osu_api_call(self) -> None:
        with patch.object(
            cheesegull_beatmaps.osu_api_v2,
            "get_beatmap",
            AsyncMock(return_value=osu_api_beatmap(10)),
        ) as get_beatmap:
            first = await fetch_beatmap(10)
            second = await fetch_beatmap(10)

        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        get_beatmap.assert_awaited_once_with(10)

    async def test_repeat_beatmapset_lookup_makes_no_second_osu_api_call(self) -> None:
        with patch.object(
            cheesegull_beatmaps.osu_api_v2,
            "get_beatmapset",
            AsyncMock(return_value=osu_api_beatmapset(1, beatmap_ids=[10, 11])),
        ) as get_beatmapset:
            first = await fetch_beatmapset(1)
            second = await fetch_beatmapset(1)

        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        get_beatmapset.assert_awaited_once_with(1)

    async def test_beatmapset_fetch_fills_its_beatmaps(self) -> None:
        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(return_value=osu_api_beatmapset(1, beatmap_ids=[10, 11])),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(return_value=osu_api_beatmap(11)),
            ) as get_beatmap,
        ):
            beatmapset = await fetch_beatmapset(1)
            beatmaps = [await fetch_beatmap(10), await fetch_beatmap(11)]

        assert beatmapset is not None
        self.assertEqual(beatmaps, beatmapset.ChildrenBeatmaps)
        get_beatmap.assert_not_awaited()

    async def test_cached_beatmapsets_count_as_their_difficulties(self) -> None:
        with (
            patch.object(
                cheesegull_beatmaps,
                "cheesegull_beatmapsets_cache",
                ExpiringLruCache(name="cheesegull_beatmapsets", max_size=3),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(
                    side_effect=lambda beatmapset_id: osu_api_beatmapset(
                        beatmapset_id,
                        beatmap_ids=[beatmapset_id * 10, beatmapset_id * 10 + 1],
                    ),
                ),
            ) as get_beatmapset,
        ):
            await fetch_beatmapset(1)
            await fetch_beatmapset(2)
            await fetch_beatmapset(2)
            await fetch_beatmapset(1)

        self.assertEqual(
            [call.args[0] for call in get_beatmapset.await_args_list],
            [1, 2, 1],
        )

    async def test_unknown_ranked_status_is_logged_and_not_served(self) -> None:
        unknown_osu_api_status = 99

        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(
                    return_value=osu_api_beatmap(10, ranked=unknown_osu_api_status),
                ),
            ),
            patch.object(
                cheesegull_beatmaps.osu_mirrors,
                "fetch_one_cheesegull_beatmap",
                AsyncMock(),
            ) as mirror_fetch,
            self.assertLogs(level="ERROR") as logs,
        ):
            result = await fetch_beatmap(10)

        self.assertIsNone(result)
        mirror_fetch.assert_not_awaited()
        self.assertEqual(
            logs.records[0].getMessage(),
            "Failed to fetch cheesegull beatmap",
        )

    async def test_entries_expire_by_ranked_status(self) -> None:
        for osu_api_status, ttl in TTL_BY_OSU_API_STATUS.items():
            with self.subTest(osu_api_status=osu_api_status):
                beatmapset_id = 100 + osu_api_status
                beatmap_id = 1000 + osu_api_status
                started_at = time.monotonic()
                with (
                    patch("app.expiring_lru_cache.time") as mock_time,
                    patch.object(
                        cheesegull_beatmaps.osu_api_v2,
                        "get_beatmapset",
                        AsyncMock(
                            return_value=osu_api_beatmapset(
                                beatmapset_id,
                                beatmap_ids=[beatmap_id],
                                ranked=osu_api_status,
                            ),
                        ),
                    ) as get_beatmapset,
                    patch.object(
                        cheesegull_beatmaps.osu_api_v2,
                        "get_beatmap",
                        AsyncMock(
                            return_value=osu_api_beatmap(
                                beatmap_id,
                                beatmapset_id=beatmapset_id,
                                ranked=osu_api_status,
                            ),
                        ),
                    ) as get_beatmap,
                ):
                    mock_time.monotonic.return_value = started_at
                    await fetch_beatmapset(beatmapset_id)

                    mock_time.monotonic.return_value = (
                        started_at + ttl.total_seconds() - 1
                    )
                    await fetch_beatmapset(beatmapset_id)
                    await fetch_beatmap(beatmap_id)
                    self.assertEqual(get_beatmapset.await_count, 1)
                    get_beatmap.assert_not_awaited()

                    mock_time.monotonic.return_value = started_at + ttl.total_seconds()
                    await fetch_beatmapset(beatmapset_id)
                    await fetch_beatmap(beatmap_id)
                    self.assertEqual(get_beatmapset.await_count, 2)
                    # The set's refetch also refreshed its beatmap.
                    get_beatmap.assert_not_awaited()

                    mock_time.monotonic.return_value = (
                        started_at + 2 * ttl.total_seconds() + 1
                    )
                    await fetch_beatmap(beatmap_id)
                    get_beatmap.assert_awaited_once()

    async def test_beatmapset_expires_by_its_shortest_lived_status(self) -> None:
        started_at = time.monotonic()
        osu_api_loved = 4
        osu_api_graveyard = -2
        loved_set = osu_api_beatmapset(1, beatmap_ids=[10, 11], ranked=osu_api_loved)
        assert loved_set.beatmaps is not None
        loved_set.beatmaps[1].ranked = osu_api_graveyard

        with (
            patch("app.expiring_lru_cache.time") as mock_time,
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(return_value=loved_set),
            ) as get_beatmapset,
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(return_value=osu_api_beatmap(11, ranked=osu_api_graveyard)),
            ) as get_beatmap,
        ):
            mock_time.monotonic.return_value = started_at
            await fetch_beatmapset(1)

            mock_time.monotonic.return_value = started_at + 60 * 60
            await fetch_beatmap(11)
            await fetch_beatmapset(1)

        get_beatmap.assert_awaited_once_with(11)
        self.assertEqual(get_beatmapset.await_count, 2)

    async def test_beatmap_fetched_alone_expires_by_its_ranked_status(self) -> None:
        for osu_api_status, ttl in TTL_BY_OSU_API_STATUS.items():
            with self.subTest(osu_api_status=osu_api_status):
                beatmap_id = 1000 + osu_api_status
                started_at = time.monotonic()
                with (
                    patch("app.expiring_lru_cache.time") as mock_time,
                    patch.object(
                        cheesegull_beatmaps.osu_api_v2,
                        "get_beatmap",
                        AsyncMock(
                            return_value=osu_api_beatmap(
                                beatmap_id,
                                ranked=osu_api_status,
                            ),
                        ),
                    ) as get_beatmap,
                ):
                    mock_time.monotonic.return_value = started_at
                    await fetch_beatmap(beatmap_id)

                    mock_time.monotonic.return_value = (
                        started_at + ttl.total_seconds() - 1
                    )
                    await fetch_beatmap(beatmap_id)
                    get_beatmap.assert_awaited_once()

                    mock_time.monotonic.return_value = started_at + ttl.total_seconds()
                    await fetch_beatmap(beatmap_id)
                    self.assertEqual(get_beatmap.await_count, 2)

    async def test_beatmapset_lookup_keeps_its_beatmaps_cached_until_it_expires(
        self,
    ) -> None:
        started_at = time.monotonic()
        ranked_ttl_seconds = timedelta(days=30).total_seconds()

        with (
            patch("app.expiring_lru_cache.time") as mock_time,
            patch.object(
                cheesegull_beatmaps,
                "cheesegull_beatmaps_cache",
                ExpiringLruCache(name="cheesegull_beatmaps", max_size=2),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(
                    side_effect=lambda beatmapset_id: osu_api_beatmapset(
                        beatmapset_id,
                        beatmap_ids=[beatmapset_id * 10, beatmapset_id * 10 + 1],
                    ),
                ),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(side_effect=lambda beatmap_id: osu_api_beatmap(beatmap_id)),
            ) as get_beatmap,
        ):
            mock_time.monotonic.return_value = started_at
            await fetch_beatmapset(1)
            # Set 2's beatmaps push set 1's out of the beatmap cache.
            await fetch_beatmapset(2)

            mock_time.monotonic.return_value = started_at + ranked_ttl_seconds - 1
            await fetch_beatmapset(1)
            await fetch_beatmap(10)
            await fetch_beatmap(11)
            get_beatmap.assert_not_awaited()

            mock_time.monotonic.return_value = started_at + ranked_ttl_seconds
            await fetch_beatmap(10)
            get_beatmap.assert_awaited_once_with(10)

    async def test_not_found_is_cached_for_five_minutes(self) -> None:
        started_at = time.monotonic()

        with (
            patch("app.expiring_lru_cache.time") as mock_time,
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(return_value=None),
            ) as get_beatmap,
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(return_value=None),
            ) as get_beatmapset,
        ):
            mock_time.monotonic.return_value = started_at
            self.assertIsNone(await fetch_beatmap(10))
            self.assertIsNone(await fetch_beatmapset(1))

            mock_time.monotonic.return_value = started_at + 5 * 60 - 1
            self.assertIsNone(await fetch_beatmap(10))
            self.assertIsNone(await fetch_beatmapset(1))
            get_beatmap.assert_awaited_once()
            get_beatmapset.assert_awaited_once()

            mock_time.monotonic.return_value = started_at + 5 * 60
            self.assertIsNone(await fetch_beatmap(10))
            self.assertIsNone(await fetch_beatmapset(1))
            self.assertEqual(get_beatmap.await_count, 2)
            self.assertEqual(get_beatmapset.await_count, 2)

    async def test_backoff_is_not_cached(self) -> None:
        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(side_effect=[OsuApiBackoffError, osu_api_beatmap(10)]),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(
                    side_effect=[
                        OsuApiBackoffError,
                        osu_api_beatmapset(1, beatmap_ids=[10]),
                    ],
                ),
            ),
        ):
            self.assertIsNone(await fetch_beatmap(10))
            self.assertIsNone(await fetch_beatmapset(1))

            self.assertIsNotNone(await fetch_beatmap(10))
            self.assertIsNotNone(await fetch_beatmapset(1))

    async def test_osu_api_failure_is_not_cached(self) -> None:
        osu_api_answer = osu_api_beatmapset(1, beatmap_ids=[10])
        mirror_answer = (
            cheesegull_beatmaps.cheesegull_beatmapset_from_osu_api_beatmapset(
                osu_api_beatmapset(1, beatmap_ids=[10, 11]),
            )
        )

        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmapset",
                AsyncMock(side_effect=[RuntimeError, RuntimeError, osu_api_answer]),
            ) as get_beatmapset,
            patch.object(
                cheesegull_beatmaps.osu_mirrors,
                "fetch_one_cheesegull_beatmapset",
                AsyncMock(side_effect=[None, mirror_answer]),
            ),
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(return_value=osu_api_beatmap(11)),
            ) as get_beatmap,
        ):
            self.assertIsNone(await fetch_beatmapset(1))
            self.assertEqual(await fetch_beatmapset(1), mirror_answer)
            # The mirror's answer did not fill the beatmaps either.
            await fetch_beatmap(11)
            get_beatmap.assert_awaited_once()

            beatmapset = await fetch_beatmapset(1)

        assert beatmapset is not None
        self.assertEqual(
            [beatmap.BeatmapID for beatmap in beatmapset.ChildrenBeatmaps],
            [10],
        )
        self.assertEqual(get_beatmapset.await_count, 3)

    async def test_a_beatmap_has_both_of_its_lengths(self) -> None:
        beatmap = cheesegull_beatmaps.cheesegull_beatmap_from_osu_api_beatmap(
            osu_api_beatmap(10),
        )
        self.assertEqual((beatmap.TotalLength, beatmap.HitLength), (120, 110))

    async def test_beatmap_osu_api_failure_is_not_cached(self) -> None:
        mirror_answer = cheesegull_beatmaps.cheesegull_beatmap_from_osu_api_beatmap(
            osu_api_beatmap(10),
        )

        with (
            patch.object(
                cheesegull_beatmaps.osu_api_v2,
                "get_beatmap",
                AsyncMock(side_effect=[RuntimeError, osu_api_beatmap(10)]),
            ) as get_beatmap,
            patch.object(
                cheesegull_beatmaps.osu_mirrors,
                "fetch_one_cheesegull_beatmap",
                AsyncMock(return_value=mirror_answer),
            ),
        ):
            self.assertEqual(await fetch_beatmap(10), mirror_answer)
            self.assertIsNotNone(await fetch_beatmap(10))

        self.assertEqual(get_beatmap.await_count, 2)


if __name__ == "__main__":
    unittest.main()
