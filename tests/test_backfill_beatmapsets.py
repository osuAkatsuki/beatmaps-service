import os
import unittest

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

from app.adapters.osu_api_v2.models import BeatmapsetExtended
from app.adapters.osu_api_v2.models import Genre
from app.adapters.osu_api_v2.models import GenreId
from app.adapters.osu_api_v2.models import Language
from app.adapters.osu_api_v2.models import LanguageId
from app.backfill_beatmapsets import match_beatmaps
from tests.test_cheesegull_beatmaps import osu_api_beatmapset

MD5 = f"{10:032x}"


def copy_of_set(
    *,
    name: str,
    title: str = "Title",
    mode: int = 0,
) -> BeatmapsetExtended:
    copy = osu_api_beatmapset(1, beatmap_ids=[10])
    assert copy.beatmaps is not None
    copy.title = title
    copy.genre = Genre(id=GenreId.UNSPECIFIED, name="Unspecified")
    copy.language = Language(id=LanguageId.UNSPECIFIED, name="Unspecified")
    copy.beatmaps[0].version = name
    copy.beatmaps[0].mode_int = mode
    return copy


def saved_name(
    copy: BeatmapsetExtended,
    our_song_name: str,
) -> tuple[str, str] | None:
    beatmaps = match_beatmaps(copy, {10: (MD5, our_song_name)})
    if beatmaps is None:
        return None
    return beatmaps[0]["song_name"], beatmaps[0]["difficulty_name"]


class BackfillBeatmapsetsTestCase(unittest.TestCase):
    def test_names_get_back_what_ours_lack(self) -> None:
        self.assertEqual(
            saved_name(copy_of_set(name="A/B", title="What?"), "Artist - What [AB]"),
            ("Artist - What? [A/B]", "A/B"),
        )

    def test_what_osu_adds_to_the_names_of_mania_maps_is_left_out(self) -> None:
        for name, mode, ours, expected in (
            ("[7K] Hard", 3, "Hard", "Hard"),
            ("[7K] Hard", 3, "[7K] Hard", "[7K] Hard"),
            ("[7K] Hard", 0, "[7K] Hard", "[7K] Hard"),
        ):
            with self.subTest(name=name, mode=mode, ours=ours):
                self.assertEqual(
                    saved_name(
                        copy_of_set(name=name, mode=mode),
                        f"Artist - Title [{ours}]",
                    ),
                    (f"Artist - Title [{expected}]", expected),
                )

    def test_osu_is_asked_if_ours_differs(self) -> None:
        copy = copy_of_set(name="Hard")
        ours = (MD5, "Artist - Title [Hard]")
        self.assertIsNotNone(match_beatmaps(copy, {10: ours}))
        for name, other in (
            ("another name", {10: (MD5, "Artist - Title [Insane]")}),
            ("another version", {10: ("b" * 32, "Artist - Title [Hard]")}),
            ("one that the copy lacks", {10: ours, 11: ours}),
            ("none of these", {}),
        ):
            with self.subTest(name):
                self.assertIsNone(match_beatmaps(copy, other))

        copy.genre = None
        self.assertIsNone(match_beatmaps(copy, {10: ours}))
