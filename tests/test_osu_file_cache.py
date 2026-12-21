import hashlib
import os
import time
import unittest
from datetime import datetime
from datetime import timezone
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
os.environ.setdefault("AWS_S3_ENDPOINT_URL", "test")
os.environ.setdefault("AWS_S3_REGION_NAME", "test")
os.environ.setdefault("AWS_S3_BUCKET_NAME", "test")
os.environ.setdefault("AWS_S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DISCORD_BEATMAP_UPDATES_WEBHOOK_URL", "test")
os.environ.setdefault("MINO_INCREASED_RATELIMIT_KEY", "test")
os.environ.setdefault("OSU_DIRECT_INCREASED_RATELIMIT_KEY", "test")

from app.adapters import osu_api_v1
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.usecases import akatsuki_beatmaps
from app.usecases import osu_files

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
    )
    beatmap.latest_update = int(time.time()) - 2 * 24 * 60 * 60  # due a refresh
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
                akatsuki_beatmaps.akatsuki_beatmaps,
                "create_or_replace",
                AsyncMock(side_effect=lambda beatmap: beatmap),
            ),
            patch.object(
                akatsuki_beatmaps.aws_s3,
                "delete_object",
                AsyncMock(),
            ) as delete_object,
        ):
            refreshed = await akatsuki_beatmaps._update_from_osu_api(
                make_cached_beatmap(file_md5),
            )

        assert refreshed is not None
        self.assertEqual(refreshed.beatmap_md5, file_md5)
        delete_object.assert_not_awaited()


class OsuFileCacheTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_serves_the_cached_file_without_the_osu_api_while_unchanged(
        self,
    ) -> None:
        with (
            patch.object(
                osu_files.aws_s3,
                "get_object_data",
                AsyncMock(return_value=OSU_FILE),
            ),
            patch.object(
                osu_files.akatsuki_beatmaps,
                "fetch_one_by_id",
                AsyncMock(
                    return_value=make_cached_beatmap(hashlib.md5(OSU_FILE).hexdigest()),
                ),
            ),
            patch.object(
                osu_files.osu_api_v1,
                "fetch_beatmap_osu_file_data",
                AsyncMock(),
            ) as osu_api_fetch,
        ):
            data = await osu_files.fetch_beatmap_osu_file_data(1)

        self.assertEqual(data, OSU_FILE)
        osu_api_fetch.assert_not_awaited()

    async def test_downloads_the_file_again_once_its_md5_changed(self) -> None:
        with (
            patch.object(
                osu_files.aws_s3,
                "get_object_data",
                AsyncMock(return_value=OSU_FILE),
            ),
            patch.object(
                osu_files.akatsuki_beatmaps,
                "fetch_one_by_id",
                AsyncMock(
                    return_value=make_cached_beatmap(
                        hashlib.md5(CHANGED_OSU_FILE).hexdigest(),
                    ),
                ),
            ),
            patch.object(
                osu_files.osu_api_v1,
                "fetch_beatmap_osu_file_data",
                AsyncMock(return_value=CHANGED_OSU_FILE),
            ) as osu_api_fetch,
            patch.object(
                osu_files.aws_s3,
                "save_object_data",
                AsyncMock(),
            ) as save_object_data,
        ):
            data = await osu_files.fetch_beatmap_osu_file_data(1)

        self.assertEqual(data, CHANGED_OSU_FILE)
        osu_api_fetch.assert_awaited_once()
        save_object_data.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
