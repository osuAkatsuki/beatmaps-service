import hashlib
import os
import tempfile
import time
import unittest
from datetime import datetime
from datetime import timezone
from pathlib import Path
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

from app import settings
from app.adapters import osu_api_v1
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.api.internal.v1.osu_api_v1 import download_beatmap_osu_file
from app.repositories import stored_osu_files
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.usecases import akatsuki_beatmaps
from app.usecases import osu_files
from app.usecases.beatmap_measurements import Measurements

OSU_FILE = b"""osu file format v14

[General]
AudioFilename: audio.mp3

[Metadata]
Title: Test
"""
CHANGED_OSU_FILE = OSU_FILE + b"Version: Changed\n"


def make_osu_api_beatmap(file_md5: str) -> osu_api_v1.Beatmap:
    return osu_api_v1.Beatmap(
        approved=1,
        submit_date=datetime(2020, 1, 1, tzinfo=timezone.utc),
        approved_date=datetime(2020, 2, 1, tzinfo=timezone.utc),
        last_update=datetime(2020, 1, 15, tzinfo=timezone.utc),
        artist="Artist",
        artist_unicode=None,
        beatmap_id=1,
        beatmapset_id=1,
        bpm=180.0,
        creator="Mapper",
        creator_id=2,
        difficultyrating=5.0,
        diff_aim=2.5,
        diff_speed=2.5,
        diff_size=4.0,
        diff_overall=8.0,
        diff_approach=9.0,
        diff_drain=5.0,
        hit_length=120,
        source="",
        genre_id=1,
        language_id=1,
        title="Title",
        title_unicode=None,
        total_length=130,
        version="Insane",
        file_md5=file_md5,
        mode=0,
        tags="",
        favourite_count=0,
        rating=9.0,
        playcount=0,
        passcount=0,
        count_normal=100,
        count_slider=50,
        count_spinner=1,
        max_combo=300,
        storyboard=0,
        video=0,
        download_unavailable=0,
        audio_unavailable=0,
    )


def make_cached_beatmap(file_md5: str) -> AkatsukiBeatmap:
    beatmap = akatsuki_beatmaps._parse_akatsuki_beatmap_from_osu_api_v1_response(
        make_osu_api_beatmap(file_md5),
        measurements=Measurements(max_combo=300, hit_length=120, total_length=130),
    )
    beatmap.latest_update = int(time.time()) - 60 * 24 * 60 * 60  # due a refresh
    return beatmap


class RefreshKeepsCachedOsuFileTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_refreshing_an_unchanged_beatmap_keeps_its_cached_osu_file(
        self,
    ) -> None:
        file_md5 = hashlib.md5(OSU_FILE).hexdigest()
        with (
            patch.object(
                akatsuki_beatmaps.osu_api_v1,
                "fetch_one_beatmap",
                AsyncMock(return_value=make_osu_api_beatmap(file_md5)),
            ),
            patch.object(
                akatsuki_beatmaps,
                "_save_from_osu_api",
                AsyncMock(return_value=make_cached_beatmap(file_md5)),
            ),
            patch.object(
                akatsuki_beatmaps.stored_osu_files,
                "delete",
                AsyncMock(),
            ) as delete_file,
        ):
            refreshed = await akatsuki_beatmaps._update_from_osu_api(
                make_cached_beatmap(file_md5),
            )

        assert refreshed is not None
        self.assertEqual(refreshed.beatmap_md5, file_md5)
        delete_file.assert_not_awaited()


async def fetch_file(*, ask_osu: bool = True) -> bytes | None:
    return await osu_files.fetch_beatmap_osu_file_data(1, ask_osu=ask_osu)


class OsuFileTestCase(unittest.IsolatedAsyncioTestCase):
    """Beatmap 1 has the md5 of OSU_FILE, and no source has its file unless a test says so."""

    def setUp(self) -> None:
        beatmap = make_cached_beatmap(hashlib.md5(OSU_FILE).hexdigest())
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.stored_file = Path(folder.name) / "1.osu"
        patcher = patch.object(settings, "OSU_FILES_DIR", Path(folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.beatmap = self.patch(
            osu_files.akatsuki_beatmaps,
            "fetch_one_by_id",
            beatmap,
        )
        self.nekoha = self.patch(osu_files.nekoha, "fetch_osu_file_data", None)
        self.osu = self.patch(
            osu_files.osu_api_v1,
            "fetch_beatmap_osu_file_data",
            None,
        )

    def patch(self, target: object, name: str, return_value: object) -> AsyncMock:
        patcher = patch.object(target, name, AsyncMock(return_value=return_value))
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_serves_the_cached_file_without_asking_anyone_while_unchanged(
        self,
    ) -> None:
        self.stored_file.write_bytes(OSU_FILE)

        self.assertEqual(await fetch_file(), OSU_FILE)
        self.nekoha.assert_not_awaited()
        self.osu.assert_not_awaited()

    async def test_a_version_that_is_stored_is_not_downloaded(self) -> None:
        self.stored_file.write_bytes(OSU_FILE)

        self.assertEqual(
            await osu_files.fetch_version(
                beatmap_id=1,
                beatmap_md5=hashlib.md5(OSU_FILE).hexdigest(),
                ask_osu=True,
            ),
            OSU_FILE,
        )
        self.nekoha.assert_not_awaited()
        self.osu.assert_not_awaited()

    async def test_only_the_file_itself_is_left_in_the_folder(self) -> None:
        self.nekoha.return_value = OSU_FILE
        await fetch_file()
        self.assertEqual(list(self.stored_file.parent.iterdir()), [self.stored_file])

        await stored_osu_files.delete(1)
        await stored_osu_files.delete(1)
        self.assertEqual(list(self.stored_file.parent.iterdir()), [])

    async def test_a_file_is_served_even_if_it_cannot_be_stored(self) -> None:
        self.nekoha.return_value = OSU_FILE
        with (
            patch.object(settings, "OSU_FILES_DIR", Path("/nonexistent")),
            self.assertLogs(level="ERROR"),
        ):
            self.assertEqual(await fetch_file(), OSU_FILE)

    async def test_downloads_the_file_again_once_its_md5_changed(self) -> None:
        self.stored_file.write_bytes(CHANGED_OSU_FILE)
        self.osu.return_value = OSU_FILE

        self.assertEqual(await fetch_file(), OSU_FILE)
        self.osu.assert_awaited_once()
        self.assertEqual(self.stored_file.read_bytes(), OSU_FILE)

    async def test_does_not_ask_osu_for_a_file_that_nekoha_has(self) -> None:
        self.nekoha.return_value = OSU_FILE

        self.assertEqual(await fetch_file(), OSU_FILE)
        self.osu.assert_not_awaited()
        self.assertEqual(self.stored_file.read_bytes(), OSU_FILE)

    async def test_asks_osu_when_nekoha_has_another_version(self) -> None:
        self.nekoha.return_value = CHANGED_OSU_FILE
        self.osu.return_value = OSU_FILE

        self.assertEqual(await fetch_file(), OSU_FILE)

    async def test_asks_only_osu_for_a_beatmap_without_a_known_md5(self) -> None:
        self.beatmap.return_value = None
        self.osu.return_value = OSU_FILE

        self.assertEqual(await fetch_file(), OSU_FILE)
        self.nekoha.assert_not_awaited()

    async def test_serves_the_old_file_while_osu_cannot_be_asked(self) -> None:
        self.stored_file.write_bytes(CHANGED_OSU_FILE)
        self.osu.side_effect = OsuApiBackoffError()

        self.assertEqual(
            await fetch_file(),
            CHANGED_OSU_FILE,
        )

    async def test_does_not_ask_osu_for_work_on_many_beatmaps(self) -> None:
        self.osu.return_value = OSU_FILE
        self.assertIsNone(await fetch_file(ask_osu=False))

        response = await download_beatmap_osu_file(1, ask_osu=False)
        self.assertEqual(response.status_code, 404)

        self.nekoha.return_value = OSU_FILE
        self.assertEqual(await fetch_file(ask_osu=False), OSU_FILE)
        self.osu.assert_not_awaited()

    async def test_only_a_file_that_does_not_exist_is_not_found(self) -> None:
        response = await download_beatmap_osu_file(1)
        self.assertEqual(response.status_code, 404)

        self.osu.side_effect = OsuApiBackoffError()
        response = await download_beatmap_osu_file(1)
        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
