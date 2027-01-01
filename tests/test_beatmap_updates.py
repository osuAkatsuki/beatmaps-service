import asyncio
import contextlib
import os
import time
import unittest
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock
from unittest.mock import Mock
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

from redis.exceptions import ConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError

from app import job_scheduling
from app import state
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.common_models import GameMode
from app.common_models import RankedStatus
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.usecases import akatsuki_beatmaps
from app.usecases.beatmap_measurements import Measurements
from app.usecases.beatmap_measurements import UnknownMaxComboError
from tests.test_osu_file_cache import make_cached_beatmap
from tests.test_osu_file_cache import make_osu_api_beatmap

OLD_VERSION = "a" * 32
NEW_VERSION = "b" * 32
UNKNOWN_VERSION = "c" * 32

PENDING = RankedStatus.PENDING
RANKED = RankedStatus.RANKED
APPROVED = RankedStatus.APPROVED
QUALIFIED = RankedStatus.QUALIFIED
LOVED = RankedStatus.LOVED

MEASURED = Measurements(max_combo=299, hit_length=118, total_length=128)

OSU_API_STATUSES = {PENDING: 0, RANKED: 1, APPROVED: 2, QUALIFIED: 3, LOVED: 4}


class FakeRedis:
    def __init__(self) -> None:
        self.expiries: dict[str, timedelta] = {}
        self.failure: RedisError | None = None

    async def exists(self, key: str) -> int:
        self._raise_if_failing()
        return int(key in self.expiries)

    async def set(self, key: str, value: int, *, ex: timedelta) -> None:
        self._raise_if_failing()
        self.expiries[key] = ex

    def _raise_if_failing(self) -> None:
        if self.failure is not None:
            raise self.failure


class BeatmapUpdatesTestCase(unittest.IsolatedAsyncioTestCase):
    """The database has one beatmap, or none, and osu! has its newest version."""

    def setUp(self) -> None:
        self.saved: AkatsukiBeatmap | None = None
        self.osu_status = PENDING
        self.osu_version = NEW_VERSION
        self.osu_mode = GameMode.OSU
        self.while_waiting_for_osu = Mock()
        self.others_of_the_set: list[object] = []
        self.unmeasurable: list[object] = []
        self.osu_beatmap_is_gone = False
        self.saved_ids: set[int] = set()
        self.is_set_complete = False
        self.save_stars = AsyncMock()

        async def fetch_from_osu(
            beatmap_id: int | None = None,
            beatmap_md5: str | None = None,
        ) -> object:
            self.while_waiting_for_osu()
            if self.osu_beatmap_is_gone or beatmap_md5 not in (None, self.osu_version):
                return None
            beatmap = make_osu_api_beatmap(self.osu_version)
            beatmap.approved = OSU_API_STATUSES[self.osu_status]
            beatmap.mode = self.osu_mode
            beatmap.diff_size = 7.0
            return beatmap

        async def fetch_set_from_osu(beatmapset_id: int) -> list[object]:
            beatmap = await fetch_from_osu()
            return [b for b in (beatmap, *self.others_of_the_set) if b is not None]

        async def measure(osu_api_beatmap: object) -> Measurements:
            if osu_api_beatmap in self.unmeasurable:
                raise UnknownMaxComboError
            return MEASURED

        async def fetch_saved(beatmap_id: int) -> AkatsukiBeatmap | None:
            return self.saved.model_copy() if self.saved else None

        async def fetch_saved_version(beatmap_md5: str) -> AkatsukiBeatmap | None:
            if self.saved is None or self.saved.beatmap_md5 != beatmap_md5:
                return None
            return self.saved.model_copy()

        async def fetch_saved_set(beatmapset_id: int) -> list[AkatsukiBeatmap]:
            return [self.saved.model_copy()] if self.saved else []

        async def save(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap:
            self.saved_ids.add(beatmap.beatmap_id)
            if beatmap.beatmap_id == 1:
                self.saved = beatmap
            return beatmap

        async def delete(beatmap_md5: str) -> None:
            self.saved = None

        async def update_is_set_complete(
            beatmapset_id: int,
            *,
            is_complete: bool,
        ) -> None:
            self.is_set_complete = is_complete

        async def update_latest_update(beatmap_id: int, *, latest_update: int) -> None:
            assert self.saved is not None
            self.saved.latest_update = latest_update

        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[None]:
            yield

        repository = akatsuki_beatmaps.akatsuki_beatmaps
        for target, name, replacement in (
            (akatsuki_beatmaps.osu_api_v1, "fetch_one_beatmap", fetch_from_osu),
            (akatsuki_beatmaps.osu_api_v1, "fetch_beatmapset", fetch_set_from_osu),
            (akatsuki_beatmaps.beatmap_measurements, "measure", measure),
            (repository, "fetch_one_by_id", fetch_saved),
            (repository, "fetch_one_by_id_and_lock", fetch_saved),
            (repository, "fetch_one_by_md5", fetch_saved_version),
            (repository, "fetch_all_by_set", fetch_saved_set),
            (repository, "delete_by_md5", delete),
            (akatsuki_beatmaps.stored_osu_files, "delete", AsyncMock()),
            (repository, "update_is_set_complete", update_is_set_complete),
            (repository, "update_latest_update", update_latest_update),
            (repository, "create_or_replace", save),
            (repository, "update", save),
            (akatsuki_beatmaps.beatmap_stars, "save", self.save_stars),
            (akatsuki_beatmaps.discord_webhooks, "schedule_hook", Mock()),
        ):
            patcher = patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.redis = FakeRedis()
        for name, replacement in (
            ("database", Mock(transaction=transaction)),
            ("redis", self.redis),
        ):
            patcher = patch.object(state, name, replacement, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def save_old_version(self, status: RankedStatus, *, frozen: bool) -> None:
        self.saved = make_cached_beatmap(OLD_VERSION)
        self.saved.ranked = status
        self.saved.ranked_status_freezed = frozen
        self.saved.playcount = 500

    async def fetch_and_refresh(self) -> AkatsukiBeatmap | None:
        beatmap = await akatsuki_beatmaps.fetch_one_by_id(1)
        await job_scheduling.await_running_jobs(timeout=1)
        return beatmap

    async def test_an_updated_beatmap_keeps_its_status_however_it_is_looked_up(
        self,
    ) -> None:
        for name, look_up in (
            ("id", lambda: akatsuki_beatmaps.fetch_one_by_id(1)),
            ("old md5", lambda: akatsuki_beatmaps.fetch_one_by_md5(OLD_VERSION)),
            ("new md5", lambda: akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION)),
        ):
            with self.subTest(name):
                self.save_old_version(RANKED, frozen=True)
                await look_up()
                await job_scheduling.await_running_jobs(timeout=1)
                assert self.saved is not None
                self.assertEqual(self.saved.beatmap_md5, NEW_VERSION)
                self.assertEqual(self.saved.ranked, RANKED)
                self.assertTrue(self.saved.ranked_status_freezed)
                self.assertEqual(self.saved.playcount, 0)

    async def test_an_unchanged_beatmap_keeps_its_plays(self) -> None:
        self.save_old_version(RANKED, frozen=True)
        self.osu_version = OLD_VERSION
        await self.fetch_and_refresh()
        assert self.saved is not None
        self.assertEqual(self.saved.playcount, 500)

    async def test_stars_are_saved_with_new_and_old_beatmaps(self) -> None:
        stars = make_osu_api_beatmap(NEW_VERSION).difficultyrating
        for saved in (None, make_cached_beatmap(OLD_VERSION)):
            with self.subTest(saved=saved):
                self.saved = saved
                self.save_stars.reset_mock()
                await self.fetch_and_refresh()
                self.save_stars.assert_awaited_with(
                    1,
                    beatmap_md5=NEW_VERSION,
                    stars=stars,
                )

    async def test_only_mania_maps_have_a_key_count(self) -> None:
        for mode, key_count in ((GameMode.MANIA, 7), (GameMode.OSU, None)):
            with self.subTest(mode):
                self.osu_mode = mode
                self.save_old_version(RANKED, frozen=True)
                await self.fetch_and_refresh()
                assert self.saved is not None
                self.assertEqual(self.saved.key_count, key_count)

    async def test_names_are_saved_as_osu_sends_them(self) -> None:
        osu_api_beatmap = make_osu_api_beatmap(NEW_VERSION)
        osu_api_beatmap.title = 'What? | "Re:Zero" <3'
        osu_api_beatmap.version = "A/B"
        beatmap = akatsuki_beatmaps._parse_akatsuki_beatmap_from_osu_api_v1_response(
            osu_api_beatmap,
            measurements=MEASURED,
        )
        self.assertEqual(beatmap.song_name, 'Artist - What? | "Re:Zero" <3 [A/B]')
        # The client compares it with the name of the file that it has.
        self.assertEqual(
            beatmap.file_name,
            "Artist - What  ReZero 3 (Mapper) [AB].osu",
        )

    async def test_a_set_is_complete_once_all_of_its_beatmaps_are_saved(self) -> None:
        self.assertTrue(await akatsuki_beatmaps.save_beatmapset(1))
        self.assertTrue(self.is_set_complete)

        added = make_osu_api_beatmap(UNKNOWN_VERSION)
        added.beatmap_id = 2
        self.others_of_the_set = [added]
        self.unmeasurable = [added]
        self.assertFalse(await akatsuki_beatmaps.save_beatmapset(1))
        self.assertFalse(self.is_set_complete)

        self.unmeasurable = []
        self.assertTrue(await akatsuki_beatmaps.save_beatmapset(1))
        self.assertTrue(self.is_set_complete)

    async def test_a_set_is_not_complete_if_one_was_added_while_it_was_saved(
        self,
    ) -> None:
        added = make_cached_beatmap(UNKNOWN_VERSION)
        added.beatmap_id = 2
        self.save_old_version(PENDING, frozen=False)
        assert self.saved is not None
        with patch.object(
            akatsuki_beatmaps.akatsuki_beatmaps,
            "fetch_all_by_set",
            AsyncMock(side_effect=[[self.saved], [self.saved, added]]),
        ):
            self.assertFalse(await akatsuki_beatmaps.save_beatmapset(1))
        self.assertFalse(self.is_set_complete)

    async def test_looking_up_a_beatmap_keeps_another_one_with_the_same_md5(
        self,
    ) -> None:
        for other_is_gone in (False, True):
            with self.subTest(other_is_gone=other_is_gone):
                self.save_old_version(RANKED, frozen=True)
                self.osu_version = OLD_VERSION
                found_on_osu = make_osu_api_beatmap(OLD_VERSION)
                found_on_osu.beatmap_id = 2
                self.osu_beatmap_is_gone = other_is_gone
                found = await akatsuki_beatmaps._save_new(found_on_osu)
                await job_scheduling.await_running_jobs(timeout=1)
                self.assertEqual(self.saved is None, other_is_gone)
                self.assertEqual(found is not None, other_is_gone)

    async def test_saving_a_set_keeps_another_beatmap_with_the_same_md5(self) -> None:
        self.save_old_version(RANKED, frozen=True)
        other = make_osu_api_beatmap(OLD_VERSION)
        other.beatmap_id = 2
        self.osu_beatmap_is_gone = True
        self.others_of_the_set = [other]
        self.assertFalse(await akatsuki_beatmaps.save_beatmapset(1))
        self.assertNotIn(2, self.saved_ids)

    async def test_a_set_keeps_what_osu_lacks_if_it_was_played_or_ranked_here(
        self,
    ) -> None:
        self.osu_beatmap_is_gone = True
        for plays, frozen, is_deleted in (
            (0, False, True),
            (1, False, False),
            (0, True, False),
        ):
            with self.subTest(plays=plays, frozen=frozen):
                self.save_old_version(PENDING, frozen=frozen)
                assert self.saved is not None
                self.saved.playcount = plays
                await akatsuki_beatmaps.save_beatmapset(1)
                self.assertEqual(self.saved is None, is_deleted)
                # Otherwise osu! would be asked each time somebody opens the page.
                if self.saved is not None:
                    self.assertFalse(self.saved.deserves_update)

    async def test_a_beatmap_that_osu_lacks_is_deleted_when_it_is_looked_up(
        self,
    ) -> None:
        self.osu_beatmap_is_gone = True
        self.save_old_version(RANKED, frozen=True)
        await self.fetch_and_refresh()
        self.assertIsNone(self.saved)

    async def test_a_newer_answer_from_osu_is_kept(self) -> None:
        self.save_old_version(RANKED, frozen=True)
        older_answer = make_osu_api_beatmap(NEW_VERSION)
        assert self.saved is not None
        self.saved.latest_update = older_answer.received_at + 1
        await akatsuki_beatmaps._save_from_osu_api(older_answer)
        self.assertEqual(self.saved.beatmap_md5, OLD_VERSION)
        self.assertEqual(self.saved.playcount, 500)

    async def test_a_status_given_while_waiting_for_osu_is_kept(self) -> None:
        self.save_old_version(PENDING, frozen=False)
        self.while_waiting_for_osu = Mock(
            side_effect=lambda: self.save_old_version(LOVED, frozen=True),
        )
        await self.fetch_and_refresh()
        assert self.saved is not None
        self.assertEqual(self.saved.ranked, LOVED)

    async def test_what_was_measured_is_saved(self) -> None:
        for saved in (None, make_cached_beatmap(OLD_VERSION)):
            with self.subTest("new" if saved is None else "refreshed"):
                self.saved = saved
                await self.fetch_and_refresh()
                assert self.saved is not None
                self.assertEqual(
                    (
                        self.saved.max_combo,
                        self.saved.hit_length,
                        self.saved.total_length,
                    ),
                    MEASURED,
                )

    async def test_a_new_beatmap_gets_the_status_from_osu(self) -> None:
        self.osu_status = LOVED
        await akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION)
        assert self.saved is not None
        self.assertEqual(self.saved.ranked, LOVED)

    async def test_the_higher_status_wins(self) -> None:
        for ours, frozen, osus, expected in (
            # Unranked here, on purpose or not
            (PENDING, True, RANKED, RANKED),
            (PENDING, True, APPROVED, APPROVED),
            (PENDING, True, LOVED, LOVED),
            (PENDING, True, QUALIFIED, PENDING),
            (PENDING, False, RANKED, RANKED),
            (PENDING, False, QUALIFIED, QUALIFIED),
            # Loved here
            (LOVED, True, RANKED, RANKED),
            (LOVED, True, APPROVED, APPROVED),
            (LOVED, True, PENDING, LOVED),
            (LOVED, True, QUALIFIED, LOVED),
            (LOVED, False, PENDING, LOVED),
            # Ranked here
            (RANKED, True, LOVED, RANKED),
            (RANKED, True, PENDING, RANKED),
            (RANKED, True, APPROVED, RANKED),
            (RANKED, False, PENDING, RANKED),
            (APPROVED, True, RANKED, APPROVED),
            # Qualified on osu! until now
            (QUALIFIED, False, RANKED, RANKED),
            (QUALIFIED, False, PENDING, PENDING),
        ):
            with self.subTest(ours=ours.name, frozen=frozen, osus=osus.name):
                self.save_old_version(ours, frozen=frozen)
                self.osu_status = osus
                await self.fetch_and_refresh()
                assert self.saved is not None
                self.assertEqual(self.saved.ranked, expected)

    async def test_osu_is_asked_again_once_our_copy_is_old_enough(self) -> None:
        minute, hour, day = 60, 60 * 60, 24 * 60 * 60
        for ours, osus, seconds in (
            (RANKED, RANKED, 30 * day),
            (APPROVED, APPROVED, 30 * day),
            (LOVED, LOVED, 30 * day),
            (RANKED, LOVED, 30 * day),
            (QUALIFIED, QUALIFIED, 15 * minute),
            (PENDING, PENDING, hour),
            # Only osu!'s status counts
            (RANKED, PENDING, hour),
            (LOVED, PENDING, hour),
            (RANKED, QUALIFIED, 15 * minute),
            (RANKED, RankedStatus.NOT_SUBMITTED, hour),
            (PENDING, RANKED, 30 * day),
        ):
            for age, is_asked in ((seconds - 10, False), (seconds + 10, True)):
                with self.subTest(ours=ours.name, osus=osus.name, age=age):
                    self.save_old_version(ours, frozen=True)
                    assert self.saved is not None
                    self.saved.bancho_ranked_status = osus
                    self.saved.latest_update = int(time.time()) - age
                    self.while_waiting_for_osu.reset_mock()
                    await self.fetch_and_refresh()
                    self.assertEqual(self.while_waiting_for_osu.called, is_asked)

    async def test_nobody_waits_while_a_beatmap_is_refreshed(self) -> None:
        for name, look_up in (
            ("id", lambda: akatsuki_beatmaps.fetch_one_by_id(1)),
            ("md5", lambda: akatsuki_beatmaps.fetch_one_by_md5(OLD_VERSION)),
        ):
            with self.subTest(name):
                self.save_old_version(RANKED, frozen=True)
                self.while_waiting_for_osu.reset_mock()
                for _ in range(3):
                    found = await look_up()
                    assert found is not None
                    self.assertEqual(found.beatmap_md5, OLD_VERSION)
                self.while_waiting_for_osu.assert_not_called()

                await job_scheduling.await_running_jobs(timeout=1)
                self.while_waiting_for_osu.assert_called_once()
                found = await akatsuki_beatmaps.fetch_one_by_id(1)
                assert found is not None
                self.assertEqual(found.beatmap_md5, NEW_VERSION)

    async def test_a_failed_refresh_is_tried_again_by_the_next_request(self) -> None:
        self.save_old_version(RANKED, frozen=True)
        self.while_waiting_for_osu.side_effect = RuntimeError("osu! is down")
        with self.assertLogs(level="WARNING"):
            self.assertIsNotNone(await self.fetch_and_refresh())
        assert self.saved is not None
        self.assertEqual(self.saved.beatmap_md5, OLD_VERSION)

        self.while_waiting_for_osu.side_effect = None
        await self.fetch_and_refresh()
        self.assertEqual(self.saved.beatmap_md5, NEW_VERSION)

    async def test_a_beatmap_that_an_admin_unranked_gets_the_status_from_osu_first(
        self,
    ) -> None:
        for name, look_up in (
            ("id", lambda: akatsuki_beatmaps.fetch_one_by_id(1)),
            ("md5", lambda: akatsuki_beatmaps.fetch_one_by_md5(OLD_VERSION)),
        ):
            with self.subTest(name):
                self.save_old_version(PENDING, frozen=False)
                assert self.saved is not None
                self.saved.latest_update = 0
                self.osu_status = RANKED
                found = await look_up()
                assert found is not None
                self.assertEqual(found.ranked, RANKED)

    async def test_a_refresh_that_hangs_is_given_up(self) -> None:
        async def hang(beatmapset_id: int) -> None:
            await asyncio.Event().wait()

        self.save_old_version(RANKED, frozen=True)
        with (
            patch.object(akatsuki_beatmaps.osu_api_v1, "fetch_beatmapset", hang),
            patch.object(akatsuki_beatmaps, "SAVE_SET_TIMEOUT_SECONDS", 0.01),
            self.assertLogs(level="WARNING"),
        ):
            await self.fetch_and_refresh()

        await self.fetch_and_refresh()
        assert self.saved is not None
        self.assertEqual(self.saved.beatmap_md5, NEW_VERSION)

    async def test_only_so_many_beatmaps_are_refreshed_at_once(self) -> None:
        self.save_old_version(RANKED, frozen=True)
        with (
            patch.object(akatsuki_beatmaps, "MAX_SETS_SAVED_AT_ONCE", 0),
            self.assertLogs(level="WARNING"),
        ):
            self.assertIsNotNone(await self.fetch_and_refresh())
        self.while_waiting_for_osu.assert_not_called()

    async def test_osu_is_asked_only_once_a_day_about_a_beatmap_it_does_not_have(
        self,
    ) -> None:
        for _ in range(3):
            found = await akatsuki_beatmaps.fetch_one_by_md5(UNKNOWN_VERSION)
            self.assertIsNone(found)
        self.while_waiting_for_osu.assert_called_once()
        self.assertEqual(list(self.redis.expiries.values()), [timedelta(days=1)])

    async def test_a_beatmap_is_found_as_soon_as_we_have_it(self) -> None:
        self.osu_version = "a" * 32
        self.assertIsNone(await akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION))

        # It's uploaded, and somebody opens it by its id.
        self.osu_version = NEW_VERSION
        await akatsuki_beatmaps.fetch_one_by_id(1)
        self.assertIsNotNone(await akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION))

    async def test_nothing_is_remembered_while_osu_cannot_be_asked(self) -> None:
        self.while_waiting_for_osu.side_effect = OsuApiBackoffError("rate limited")
        self.assertIsNone(await akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION))
        self.assertEqual(self.redis.expiries, {})

        self.while_waiting_for_osu.side_effect = None
        self.assertIsNotNone(await akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION))

    async def test_beatmaps_are_found_without_redis(self) -> None:
        for failure in (ConnectionError(), TimeoutError()):
            with self.subTest(failure), self.assertLogs(level="WARNING"):
                self.saved = None
                self.redis.failure = failure
                self.assertIsNone(
                    await akatsuki_beatmaps.fetch_one_by_md5(UNKNOWN_VERSION),
                )
                self.assertIsNotNone(
                    await akatsuki_beatmaps.fetch_one_by_md5(NEW_VERSION),
                )

    async def test_text_that_is_not_an_md5_is_neither_asked_about_nor_remembered(
        self,
    ) -> None:
        for text in ("", "c" * 31, "c" * 60_000, "../" + "c" * 29):
            with self.subTest(length=len(text)):
                self.assertIsNone(await akatsuki_beatmaps.fetch_one_by_md5(text))
        self.while_waiting_for_osu.assert_not_called()
        self.assertEqual(self.redis.expiries, {})
