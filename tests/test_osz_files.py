import asyncio
import hashlib
import io
import logging
import os
import unittest
import zipfile
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from types import SimpleNamespace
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
os.environ.setdefault("AWS_S3_ENDPOINT_URL", "test")
os.environ.setdefault("AWS_S3_REGION_NAME", "test")
os.environ.setdefault("AWS_S3_BUCKET_NAME", "test")
os.environ.setdefault("AWS_S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DISCORD_BEATMAP_UPDATES_WEBHOOK_URL", "test")
os.environ.setdefault("MINO_INCREASED_RATELIMIT_KEY", "test")
os.environ.setdefault("OSU_DIRECT_INCREASED_RATELIMIT_KEY", "test")

from fastapi import Response

from app import job_scheduling
from app import state
from app.api.public import osz_files as osz_files_api
from app.usecases import osz_files

COPY_KEY = "osz/1.osz"
EASY_OSU_FILE = b"osu file format v14\n\n[Metadata]\nVersion:Easy\n"
HARD_OSU_FILE = b"osu file format v14\n\n[Metadata]\nVersion:Hard\n"
INSANE_OSU_FILE = b"osu file format v14\n\n[Metadata]\nVersion:Insane\n"


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def make_osz(
    *osu_files: bytes,
    other_files: dict[str, bytes] | None = None,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for index, osu_file in enumerate(osu_files):
            archive.writestr(f"Artist - Title (Mapper) [{index}].osu", osu_file)
        for name, data in (other_files or {}).items():
            archive.writestr(name, data)
    return buffer.getvalue()


OLD_OSZ = make_osz(EASY_OSU_FILE, HARD_OSU_FILE)
NEW_OSZ = make_osz(
    EASY_OSU_FILE,
    HARD_OSU_FILE,
    INSANE_OSU_FILE,
    other_files={"audio.mp3": b"audio", "bg.jpg": b"image"},
)


class RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class NoSuchKey(Exception):
    pass


class FakeBody:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aenter__(self) -> "FakeBody":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def read(self) -> bytes:
        return self.data


class FakeS3Client:
    """Keeps objects in memory, the way the S3 client answers for them."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, datetime]] = {}
        self.exceptions = SimpleNamespace(NoSuchKey=NoSuchKey)
        self.read_error: Exception | None = None
        self.read_delay_seconds = 0.0
        self.write_error: Exception | None = None
        self.writes_held = asyncio.Event()
        self.writes_held.set()
        self.writes_started: list[str] = []

    def add_copy(self, data: bytes, *, age: timedelta) -> None:
        self.objects[COPY_KEY] = (data, datetime.now(timezone.utc) - age)

    async def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        await asyncio.sleep(self.read_delay_seconds)
        if self.read_error is not None:
            raise self.read_error
        if Key not in self.objects:
            raise NoSuchKey()
        data, last_modified = self.objects[Key]
        return {"Body": FakeBody(data), "LastModified": last_modified}

    async def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:
        self.writes_started.append(Key)
        await self.writes_held.wait()
        if self.write_error is not None:
            raise self.write_error
        self.objects[Key] = (Body, datetime.now(timezone.utc))


class OszFilesTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.s3 = FakeS3Client()
        self.mirror_osz: bytes | None = NEW_OSZ
        self.table_md5s = {md5(EASY_OSU_FILE), md5(HARD_OSU_FILE)}

        self.fetch_from_mirror = AsyncMock(side_effect=lambda _: self.mirror_osz)
        for patcher in (
            patch.object(state, "s3_client", self.s3, create=True),
            patch.object(
                osz_files.osu_mirrors,
                "fetch_beatmap_zip_data",
                self.fetch_from_mirror,
            ),
            patch.object(
                osz_files.akatsuki_beatmaps,
                "fetch_md5s_by_beatmapset_id",
                AsyncMock(side_effect=lambda _: self.table_md5s),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def download(
        self,
        beatmapset_id: int = 1,
        *,
        wait_for_saves: bool = True,
    ) -> Response:
        logs = RecordingHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(logs)
        with patch.object(root_logger, "level", logging.INFO):
            try:
                response = await osz_files_api.download_beatmapset_osz(
                    beatmapset_id,
                )
                if wait_for_saves:
                    await job_scheduling.await_running_jobs(timeout=5)
            finally:
                root_logger.removeHandler(logs)
        self.served_from = [
            getattr(record, "osz_file_source", None)
            for record in logs.records
            if record.getMessage() == "Served osz file"
        ]
        return response

    def copy(self) -> bytes | None:
        if COPY_KEY not in self.s3.objects:
            return None
        data, _ = self.s3.objects[COPY_KEY]
        return data

    async def test_first_download_comes_from_mirror_and_is_copied(self) -> None:
        response = await self.download()

        self.assertEqual(response.body, NEW_OSZ)
        self.assertEqual(self.served_from, ["mirror"])
        self.fetch_from_mirror.assert_awaited_once_with(1)
        self.assertEqual(list(self.s3.objects), [COPY_KEY])
        self.assertEqual(self.copy(), NEW_OSZ)

    async def test_second_download_comes_from_copy_unchanged(self) -> None:
        first = await self.download()
        second = await self.download()

        self.assertEqual(self.served_from, ["s3_copy"])
        self.fetch_from_mirror.assert_awaited_once()
        self.assertEqual(second.status_code, first.status_code)
        self.assertEqual(second.body, first.body)
        self.assertEqual(second.headers.items(), first.headers.items())

    async def test_archive_that_isnt_complete_or_too_large_is_not_copied(self) -> None:
        cases = {
            "not a zip": b"PK\x03\x04 but not a zip",
            "cut short": NEW_OSZ[:-100],
            "no .osu file": make_osz(other_files={"audio.mp3": b"audio"}),
            "too many .osu files": make_osz(EASY_OSU_FILE, HARD_OSU_FILE),
            "too large .osu files": make_osz(EASY_OSU_FILE + b"x" * 64),
            "LZMA .osu file": make_osz(EASY_OSU_FILE, compression=zipfile.ZIP_LZMA),
            "BZIP2 .osu file": make_osz(EASY_OSU_FILE, compression=zipfile.ZIP_BZIP2),
        }
        for case, mirror_osz in cases.items():
            with (
                self.subTest(case),
                patch.object(osz_files, "MAX_OSU_FILES_PER_ARCHIVE", 1),
                patch.object(osz_files, "MAX_OSU_FILES_TOTAL_SIZE", 64),
            ):
                self.mirror_osz = mirror_osz

                response = await self.download()

                self.assertEqual(response.body, mirror_osz)
                self.assertIsNone(self.copy())

    async def test_failed_copy_does_not_break_download(self) -> None:
        self.s3.write_error = RuntimeError("S3 is down")

        response = await self.download()

        self.assertEqual(response.body, NEW_OSZ)
        self.assertIsNone(self.copy())

    async def test_only_a_few_copies_are_saved_at_once(self) -> None:
        self.s3.writes_held.clear()

        for beatmapset_id in (1, 2, 1, 3):
            response = await self.download(beatmapset_id, wait_for_saves=False)
            self.assertEqual(response.body, NEW_OSZ)
        await asyncio.sleep(0.01)
        self.assertEqual(self.s3.writes_started, ["osz/1.osz", "osz/2.osz"])

        self.s3.writes_held.set()
        await job_scheduling.await_running_jobs(timeout=5)
        await self.download(3)
        self.assertEqual(
            sorted(self.s3.objects),
            ["osz/1.osz", "osz/2.osz", "osz/3.osz"],
        )

    async def test_copy_that_takes_too_long_to_save_is_given_up(self) -> None:
        self.s3.writes_held.clear()

        with patch.object(osz_files, "COPY_SAVE_TIMEOUT_SECONDS", 0.01):
            response = await self.download()

        self.assertEqual(response.body, NEW_OSZ)
        self.assertIsNone(self.copy())
        self.assertEqual(osz_files._beatmapset_ids_being_copied, set())

    async def test_copy_with_every_difficulty_in_table_is_used(self) -> None:
        self.s3.add_copy(NEW_OSZ, age=timedelta(days=30))

        response = await self.download()

        self.assertEqual(response.body, NEW_OSZ)
        self.assertEqual(self.served_from, ["s3_copy"])
        self.fetch_from_mirror.assert_not_awaited()

    async def test_copy_is_used_when_table_has_no_difficulties_of_set(self) -> None:
        self.table_md5s = set()
        self.s3.add_copy(OLD_OSZ, age=timedelta(days=30))

        response = await self.download()

        self.assertEqual(response.body, OLD_OSZ)
        self.fetch_from_mirror.assert_not_awaited()

    async def test_outdated_copy_is_fetched_again_and_replaced(self) -> None:
        self.table_md5s.add(md5(INSANE_OSU_FILE))
        self.s3.add_copy(OLD_OSZ, age=timedelta(hours=25))

        response = await self.download()

        self.assertEqual(response.body, NEW_OSZ)
        self.assertEqual(self.served_from, ["mirror"])
        self.assertEqual(self.copy(), NEW_OSZ)

    async def test_outdated_copy_saved_within_a_day_is_used(self) -> None:
        self.table_md5s.add(md5(INSANE_OSU_FILE))
        self.s3.add_copy(OLD_OSZ, age=timedelta(hours=23))

        response = await self.download()

        self.assertEqual(response.body, OLD_OSZ)
        self.assertEqual(self.served_from, ["s3_copy"])
        self.fetch_from_mirror.assert_not_awaited()

    async def test_outdated_copy_is_used_when_mirrors_fail(self) -> None:
        self.table_md5s.add(md5(INSANE_OSU_FILE))
        self.s3.add_copy(OLD_OSZ, age=timedelta(days=2))
        self.mirror_osz = None

        response = await self.download()

        self.assertEqual(response.body, OLD_OSZ)
        self.assertEqual(self.served_from, ["outdated_s3_copy_as_mirrors_failed"])
        self.assertEqual(self.copy(), OLD_OSZ)

    async def test_set_without_copy_that_mirrors_lack_is_not_found(self) -> None:
        self.mirror_osz = None

        response = await self.download()

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.served_from, [])

    async def test_mirrors_serve_when_s3_fails_or_is_slow(self) -> None:
        self.s3.add_copy(NEW_OSZ, age=timedelta(days=30))
        for case in ("fails", "is slow"):
            with (
                self.subTest(case),
                patch.object(osz_files, "S3_READ_TIMEOUT_SECONDS", 0.01),
            ):
                if case == "fails":
                    self.s3.read_error = RuntimeError("S3 is down")
                else:
                    self.s3.read_error = None
                    self.s3.read_delay_seconds = 1.0

                response = await self.download()

                self.assertEqual(response.body, NEW_OSZ)
                self.assertEqual(self.served_from, ["mirror"])


if __name__ == "__main__":
    unittest.main()
