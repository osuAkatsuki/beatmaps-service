import os
import sys
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import httpx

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

sys.path.insert(0, str(Path(__file__).parent))

from test_cheesegull_beatmaps import osu_api_beatmapset_data

from app.adapters.osu_mirrors.backends import nekoha


class NekohaLookupTestCase(unittest.IsolatedAsyncioTestCase):
    def answer_with(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        client = httpx.AsyncClient(
            base_url="https://nekoha.test",
            transport=httpx.MockTransport(handler),
        )
        patcher = patch.object(nekoha, "lookup_http_client", client)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_reads_a_beatmapset_with_the_fields_that_nekoha_leaves_empty(
        self,
    ) -> None:
        beatmapset_data = osu_api_beatmapset_data(1, beatmap_ids=[10], ranked=1) | {
            "play_count": None,
            "can_be_hyped": None,
            "discussion_enabled": None,
            "discussion_locked": None,
            "nominations_summary": None,
        }
        self.answer_with(lambda _: httpx.Response(200, json=beatmapset_data))

        beatmapset = await nekoha.fetch_beatmapset(1)

        assert beatmapset is not None and beatmapset.beatmaps is not None
        self.assertEqual([beatmap.id for beatmap in beatmapset.beatmaps], [10])

    async def test_finds_nothing_while_nekoha_is_down_or_answers_something_else(
        self,
    ) -> None:
        def time_out(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("", request=request)

        answers: dict[str, Callable[[httpx.Request], httpx.Response]] = {
            "not found": lambda _: httpx.Response(404),
            "down": lambda _: httpx.Response(502),
            "too slow": time_out,
            "not a beatmap": lambda _: httpx.Response(200, text="<html>"),
        }
        for name, answer in answers.items():
            with self.subTest(name):
                self.answer_with(answer)
                self.assertIsNone(await nekoha.fetch_beatmap(10))
                self.assertIsNone(await nekoha.fetch_beatmapset(1))


if __name__ == "__main__":
    unittest.main()
