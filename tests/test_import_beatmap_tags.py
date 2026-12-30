import os
import unittest
from collections import Counter
from typing import Any
from unittest.mock import AsyncMock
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

from app import import_beatmap_tags
from app.import_beatmap_tags import MirroredBeatmapset
from app.import_beatmap_tags import SearchableBeatmap
from app.import_beatmap_tags import Votes

# The beatmaps of a beatmapset, with None for votes that the mirror doesn't know
Beatmapset = dict[int, Votes | None]


def as_json(beatmapset: Beatmapset) -> dict[str, Any]:
    return {
        "beatmaps": [
            {
                "id": beatmap_id,
                "top_tag_ids": (
                    None
                    if votes is None
                    else [{"tag_id": tag, "count": n} for tag, n in votes.items()]
                ),
            }
            for beatmap_id, votes in beatmapset.items()
        ],
    }


class FakeMirrors:
    """Nekoha and Mino, with what their searches find, and what they have by id."""

    def __init__(self) -> None:
        self.nekoha_search_pages: list[list[Beatmapset]] = []
        self.nekoha_beatmapsets: dict[int, Beatmapset] = {}
        self.mino_search_pages: dict[int, list[list[Beatmapset]]] = {}
        self.mino_beatmapsets: dict[int, Beatmapset] = {}
        # The status codes to fail with first, by path
        self.failures: dict[str, list[int]] = {}
        self.requests: Counter[str] = Counter()

    def client(
        self,
        base_url: str,
        headers: dict[str, str] | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=base_url,
            transport=httpx.MockTransport(self.respond),
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests[request.url.path] += 1
        if self.failures.get(request.url.path):
            return httpx.Response(self.failures[request.url.path].pop(0))

        params = request.url.params
        directory, _, name = request.url.path.rpartition("/")
        if request.url.path == "/api/beatmapsets/search":
            page = page_at(self.nekoha_search_pages, int(params["page"]) - 1)
            return httpx.Response(200, json={"beatmapsets": page})
        if request.url.path == "/api/v2/search":
            pages = self.mino_search_pages.get(int(params["status"]), [])
            index = int(params["offset"]) // int(params["limit"])
            return httpx.Response(200, json=page_at(pages, index))

        if directory == "/api/beatmapsets":
            ids = [int(beatmapset_id) for beatmapset_id in name.split(",")]
            if len(ids) > 100:
                return httpx.Response(400)
            found = [
                self.nekoha_beatmapsets[n] for n in ids if n in self.nekoha_beatmapsets
            ]
            return httpx.Response(
                200,
                json={"beatmapsets": [as_json(b) for b in found]},
            )

        if int(name) not in self.mino_beatmapsets:
            return httpx.Response(404)
        return httpx.Response(200, json=as_json(self.mino_beatmapsets[int(name)]))


def page_at(pages: list[list[Beatmapset]], index: int) -> list[dict[str, Any]]:
    return [as_json(b) for b in pages[index]] if index < len(pages) else []


@patch("asyncio.sleep", AsyncMock())
class FetchVotesFromMirrorsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mirrors = FakeMirrors()

    async def fetch(self, *beatmaps: tuple[int, int]) -> dict[int, Votes]:
        with patch.object(import_beatmap_tags, "mirror_client", self.mirrors.client):
            return await import_beatmap_tags.fetch_votes_from_mirrors(
                [SearchableBeatmap(*beatmap) for beatmap in beatmaps],
            )

    async def test_every_page_of_the_searches_counts(self) -> None:
        self.mirrors.nekoha_search_pages = [[{1: {15: 1}}], [{2: {15: 2}}]]
        self.mirrors.mino_search_pages = {
            1: [[{3: {15: 3}}], [{4: {15: 4}}]],
            2: [[{5: {15: 5}}]],
            4: [[{6: {15: 6}}]],
        }
        votes = await self.fetch(*((n, n * 10) for n in range(1, 7)))
        self.assertEqual(votes, {n: {15: n} for n in range(1, 7)})

    async def test_mino_only_fills_in_what_nekoha_does_not_know(self) -> None:
        self.mirrors.nekoha_search_pages = [[{1: {15: 3}, 2: None, 3: {}}]]
        self.mirrors.mino_search_pages = {1: [[{1: {15: 2}, 2: {34: 4}, 3: {17: 1}}]]}
        votes = await self.fetch((1, 10), (2, 10), (3, 10))
        self.assertEqual(votes, {1: {15: 3}, 2: {34: 4}, 3: {}})

    async def test_beatmapsets_that_no_search_finds_are_fetched_by_id(self) -> None:
        self.mirrors.nekoha_search_pages = [[{1: {15: 3}}]]
        self.mirrors.nekoha_beatmapsets = {20: {2: {34: 4}}}
        self.mirrors.mino_beatmapsets = {30: {3: {17: 5}}}
        votes = await self.fetch((1, 10), (2, 20), (3, 30), (4, 40))
        self.assertEqual(votes, {1: {15: 3}, 2: {34: 4}, 3: {17: 5}})
        self.assertIn("/api/beatmapsets/20,30,40", self.mirrors.requests)
        self.assertNotIn("/api/v2/s/20", self.mirrors.requests)

    async def test_nekoha_is_asked_for_as_many_beatmapsets_as_it_allows(self) -> None:
        self.mirrors.nekoha_beatmapsets = {n: {n: {15: 1}} for n in range(1, 251)}
        votes = await self.fetch(*((n, n) for n in range(1, 251)))
        self.assertEqual(len(votes), 250)

    async def test_mino_is_only_asked_for_the_most_played_by_id(self) -> None:
        self.mirrors.mino_beatmapsets = {10: {1: {15: 1}}, 20: {2: {15: 2}}}
        with patch.object(import_beatmap_tags, "MINO_MAX_BEATMAPSETS_FETCHED_BY_ID", 1):
            votes = await self.fetch((2, 20), (1, 10))
        self.assertEqual(votes, {2: {15: 2}})

    async def test_beatmaps_that_are_not_searchable_are_left_out(self) -> None:
        self.mirrors.nekoha_search_pages = [[{1: {15: 3}, 99: {15: 9}}]]
        self.assertEqual(await self.fetch((1, 10)), {1: {15: 3}})

    async def test_a_request_that_fails_is_sent_again(self) -> None:
        self.mirrors.nekoha_search_pages = [[{1: {15: 3}}]]
        self.mirrors.failures["/api/beatmapsets/search"] = [502, 503]
        self.assertEqual(await self.fetch((1, 10)), {1: {15: 3}})

    async def test_a_mirror_that_keeps_failing_ends_the_import(self) -> None:
        self.mirrors.failures["/api/v2/search"] = [502, 502, 502]
        with self.assertRaises(ExceptionGroup):
            await self.fetch((1, 10))

    async def test_a_mirror_that_refuses_is_not_asked_again(self) -> None:
        self.mirrors.failures["/api/v2/search"] = [429]
        with self.assertRaises(ExceptionGroup):
            await self.fetch((1, 10))
        self.assertEqual(self.mirrors.requests["/api/v2/search"], 1)


class VotesByBeatmapTestCase(unittest.TestCase):
    def test_a_mirror_can_leave_out_votes_that_it_does_not_know(self) -> None:
        beatmapset = MirroredBeatmapset.model_validate({"beatmaps": [{"id": 1}]})
        self.assertEqual(import_beatmap_tags.votes_by_beatmap([beatmapset]), {})


class TagStrengthTestCase(unittest.TestCase):
    def test_a_tag_is_weaker_next_to_one_with_more_votes(self) -> None:
        self.assertEqual(import_beatmap_tags.tag_strength(10, {15: 10}), 10)
        self.assertEqual(import_beatmap_tags.tag_strength(10, {15: 10, 34: 20}), 5)


if __name__ == "__main__":
    unittest.main()
