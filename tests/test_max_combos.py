import hashlib
import unittest
from unittest.mock import AsyncMock
from unittest.mock import patch

from app.adapters.osu_api_v1 import Beatmap
from app.common_models import GameMode
from app.usecases import max_combos
from app.usecases.max_combos import UnknownMaxComboError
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


def beatmap_without_max_combo(**changes: object) -> Beatmap:
    beatmap = make_osu_api_beatmap(hashlib.md5(OSU_FILE).hexdigest())
    return beatmap.model_copy(update={"max_combo": None, **changes})


class MaxComboTestCase(unittest.IsolatedAsyncioTestCase):
    """Nobody has the .osu file unless a test says so."""

    def setUp(self) -> None:
        self.sources = {}
        for module, name in (
            (max_combos.osu_files.aws_s3, "get_object_data"),
            (max_combos.osu_files.nekoha, "fetch_osu_file_data"),
            (max_combos.osu_files.osu_api_v1, "fetch_beatmap_osu_file_data"),
        ):
            patcher = patch.object(module, name, AsyncMock(return_value=None))
            self.sources[name] = patcher.start()
            self.addCleanup(patcher.stop)

    async def test_what_osu_says_is_used(self) -> None:
        beatmap = beatmap_without_max_combo(max_combo=300)
        self.assertEqual(await max_combos.fetch_max_combo(beatmap), 300)

    async def test_it_is_calculated_if_osu_does_not_know(self) -> None:
        for name, source in self.sources.items():
            with self.subTest(name):
                source.return_value = OSU_FILE
                max_combo = await max_combos.fetch_max_combo(
                    beatmap_without_max_combo(),
                )
                self.assertEqual(max_combo, 5)
                source.return_value = None

    async def test_each_mode_has_its_own_rules(self) -> None:
        for name, mode, file, expected in (
            ("bananas give no combo", GameMode.FRUITS, OSU_FILE, 4),
            ("holds give combo every 0.1 s", GameMode.MANIA, MANIA_OSU_FILE, 7),
            ("only circles give combo", GameMode.TAIKO, None, 100),
        ):
            with self.subTest(name):
                self.sources["get_object_data"].return_value = file
                max_combo = await max_combos.fetch_max_combo(
                    beatmap_without_max_combo(
                        mode=mode,
                        file_md5=hashlib.md5(file or b"").hexdigest(),
                    ),
                )
                self.assertEqual(max_combo, expected)

    async def test_a_slider_without_a_path_only_gives_combo_at_its_start(self) -> None:
        file = OSU_FILE.replace(b"L|300:100,1,200", b"L|300:100,1,-200")
        self.sources["get_object_data"].return_value = file
        beatmap = beatmap_without_max_combo(file_md5=hashlib.md5(file).hexdigest())
        self.assertEqual(await max_combos.fetch_max_combo(beatmap), 3)

    async def test_a_beatmap_without_objects_has_none(self) -> None:
        beatmap = beatmap_without_max_combo(
            count_normal=0,
            count_slider=0,
            count_spinner=0,
        )
        self.assertEqual(await max_combos.fetch_max_combo(beatmap), 0)

    async def test_it_is_never_guessed(self) -> None:
        # 9,000 times across the slider, with more than 100 ticks each time
        too_extreme = OSU_FILE.replace(b"L|300:100,1,200", b"L|300:100,9000,99999")
        for name, file, file_md5 in (
            ("no file", None, "a" * 32),
            ("other version", OSU_FILE, "a" * 32),
            ("too extreme", too_extreme, hashlib.md5(too_extreme).hexdigest()),
        ):
            with self.subTest(name):
                for source in self.sources.values():
                    source.return_value = file
                with self.assertRaises(UnknownMaxComboError):
                    await max_combos.fetch_max_combo(
                        beatmap_without_max_combo(file_md5=file_md5),
                    )
