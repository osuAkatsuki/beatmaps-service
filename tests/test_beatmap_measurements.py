import hashlib
import os
import unittest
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
os.environ.setdefault("AWS_S3_ENDPOINT_URL", "test")
os.environ.setdefault("AWS_S3_REGION_NAME", "test")
os.environ.setdefault("AWS_S3_BUCKET_NAME", "test")
os.environ.setdefault("AWS_S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DISCORD_BEATMAP_UPDATES_WEBHOOK_URL", "test")
os.environ.setdefault("MINO_INCREASED_RATELIMIT_KEY", "test")
os.environ.setdefault("OSU_DIRECT_INCREASED_RATELIMIT_KEY", "test")

from app.adapters.osu_api_v1 import Beatmap
from app.common_models import GameMode
from app.usecases import beatmap_measurements
from app.usecases import osu_files
from app.usecases.beatmap_measurements import Measurements
from app.usecases.beatmap_measurements import UnknownMaxComboError
from tests.test_osu_file_cache import make_osu_api_beatmap

# A circle, a slider that gives 3 combo, and a spinner that gives 1
OSU_FILE = b"""osu file format v14

[General]
Mode: 0

[Metadata]
Title:Title

[Difficulty]
HPDrainRate:5
CircleSize:4
OverallDifficulty:8
ApproachRate:9
SliderMultiplier:1
SliderTickRate:1

[Events]
2,2500,3500

[TimingPoints]
0,500,4,2,1,50,1,0

[HitObjects]
100,100,1000,1,0,0:0:0:0:
100,100,2000,2,0,L|300:100,1,200
256,192,4000,12,0,6000,0:0:0:0:
"""

# A note, and a hold note of 0.55 seconds
MANIA_OSU_FILE = b"""osu file format v14

[General]
Mode: 3

[HitObjects]
64,192,1000,1,0,0:0:0:0:
192,192,2000,128,0,2550:0:0:0:0:
"""

# 9,000 times across the slider, with more than 100 ticks each time
TOO_EXTREME = OSU_FILE.replace(b"L|300:100,1,200", b"L|300:100,9000,99999")

# What osu! says in make_osu_api_beatmap
FROM_OSU = Measurements(max_combo=300, hit_length=120, total_length=130)


def beatmap_of(file: bytes, **changes: object) -> Beatmap:
    beatmap = make_osu_api_beatmap(hashlib.md5(file).hexdigest())
    return beatmap.model_copy(update=changes)


class MeasureTestCase(unittest.IsolatedAsyncioTestCase):
    """Nobody has the .osu file unless a test says so."""

    def setUp(self) -> None:
        self.sources = {}
        for module, name in (
            (osu_files.aws_s3, "get_object_data"),
            (osu_files.nekoha, "fetch_osu_file_data"),
            (osu_files.osu_api_v1, "fetch_beatmap_osu_file_data"),
        ):
            patcher = patch.object(module, name, AsyncMock(return_value=None))
            self.sources[name] = patcher.start()
            self.addCleanup(patcher.stop)

    async def test_the_file_is_used_rather_than_what_osu_says(self) -> None:
        self.sources["get_object_data"].return_value = OSU_FILE
        # The last object starts after 4 s, the first after 1 s, and the break takes 1 s.
        self.assertEqual(
            await beatmap_measurements.measure(beatmap_of(OSU_FILE)),
            Measurements(max_combo=5, hit_length=2, total_length=4),
        )

    async def test_what_osu_says_is_used_without_asking_it_for_the_file(self) -> None:
        osu = self.sources["fetch_beatmap_osu_file_data"]
        osu.return_value = OSU_FILE
        self.assertEqual(
            await beatmap_measurements.measure(beatmap_of(OSU_FILE)),
            FROM_OSU,
        )
        osu.assert_not_awaited()

    async def test_what_osu_says_is_used_if_the_file_cannot_be_read(self) -> None:
        self.sources["get_object_data"].return_value = TOO_EXTREME
        self.assertEqual(
            await beatmap_measurements.measure(beatmap_of(TOO_EXTREME)),
            FROM_OSU,
        )

    async def test_any_source_will_do_if_osu_gives_no_max_combo(self) -> None:
        for name, source in self.sources.items():
            with self.subTest(name):
                source.return_value = OSU_FILE
                measured = await beatmap_measurements.measure(
                    beatmap_of(OSU_FILE, max_combo=None),
                )
                self.assertEqual(measured.max_combo, 5)
                source.return_value = None

    async def test_each_mode_has_its_own_combo(self) -> None:
        for name, mode, file, expected in (
            ("bananas give no combo", GameMode.FRUITS, OSU_FILE, 4),
            ("holds give combo every 0.1 s", GameMode.MANIA, MANIA_OSU_FILE, 7),
            ("only circles give combo", GameMode.TAIKO, OSU_FILE, 1),
        ):
            with self.subTest(name):
                self.sources["get_object_data"].return_value = file
                measured = await beatmap_measurements.measure(
                    beatmap_of(file, mode=mode),
                )
                self.assertEqual(measured.max_combo, expected)

    async def test_a_slider_without_a_path_only_gives_combo_at_its_start(self) -> None:
        file = OSU_FILE.replace(b"L|300:100,1,200", b"L|300:100,1,-200")
        self.sources["get_object_data"].return_value = file
        measured = await beatmap_measurements.measure(beatmap_of(file))
        self.assertEqual(measured.max_combo, 3)

    async def test_a_max_combo_of_0_can_be_real_without_a_file(self) -> None:
        for name, changes, expected in (
            ("only circles give combo", {"mode": GameMode.TAIKO}, 100),
            (
                "no objects",
                {"count_normal": 0, "count_slider": 0, "count_spinner": 0},
                0,
            ),
        ):
            with self.subTest(name):
                measured = await beatmap_measurements.measure(
                    beatmap_of(OSU_FILE, max_combo=None, **changes),
                )
                self.assertEqual(measured.max_combo, expected)

    async def test_the_max_combo_is_never_guessed(self) -> None:
        for name, wanted, available in (
            ("no file", OSU_FILE, None),
            ("other version", OSU_FILE, MANIA_OSU_FILE),
            ("too extreme", TOO_EXTREME, TOO_EXTREME),
        ):
            with self.subTest(name):
                for source in self.sources.values():
                    source.return_value = available
                with self.assertRaises(UnknownMaxComboError):
                    await beatmap_measurements.measure(
                        beatmap_of(wanted, max_combo=None),
                    )
