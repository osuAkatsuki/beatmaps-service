import os
import unittest
from collections.abc import AsyncIterator
from collections.abc import Callable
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
os.environ.setdefault("AWS_S3_ENDPOINT_URL", "test")
os.environ.setdefault("AWS_S3_REGION_NAME", "test")
os.environ.setdefault("AWS_S3_BUCKET_NAME", "test")
os.environ.setdefault("AWS_S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DISCORD_BEATMAP_UPDATES_WEBHOOK_URL", "test")
os.environ.setdefault("MINO_INCREASED_RATELIMIT_KEY", "test")
os.environ.setdefault("OSU_DIRECT_INCREASED_RATELIMIT_KEY", "test")

from app import import_beatmap_tags
from app.adapters.osu_mirrors.backends import AbstractBeatmapMirror
from app.adapters.osu_mirrors.backends.mino import RANKED_STATUSES
from app.adapters.osu_mirrors.backends.mino import MinoMirror
from app.adapters.osu_mirrors.backends.nekoha import NekohaMirror
from app.adapters.osu_mirrors.tags import Votes
from app.repositories.beatmap_tags import strength


def beatmapset(beatmap_id: int, votes: Votes | None) -> dict[str, Any]:
    """As the mirrors return it, with a single beatmap."""
    top_tag_ids = (
        [{"tag_id": tag_id, "count": count} for tag_id, count in votes.items()]
        if votes is not None
        else None
    )
    return {"beatmaps": [{"id": beatmap_id, "top_tag_ids": top_tag_ids}]}


def answer_with(
    handler: Callable[[httpx.Request], httpx.Response],
    mirror: AbstractBeatmapMirror,
) -> AbstractBeatmapMirror:
    mirror.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return mirror


async def collect(pages: AsyncIterator[dict[int, Votes]]) -> dict[int, Votes]:
    return {
        beatmap_id: votes async for page in pages for beatmap_id, votes in page.items()
    }


@patch("asyncio.sleep", AsyncMock())
class MirrorTagsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_nekoha_returns_every_page(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            page = int(request.url.params["page"])
            beatmapsets = [beatmapset(page, {15: page})] if page <= 20 else []
            return httpx.Response(200, json={"beatmapsets": beatmapsets})

        votes = await collect(
            answer_with(handler, NekohaMirror()).fetch_votes_on_ranked_beatmaps(),
        )

        self.assertEqual(votes, {page: {15: page} for page in range(1, 21)})

    async def test_mino_returns_every_page_of_every_status(self) -> None:
        beatmapsets = {
            ("1", "0"): [beatmapset(1, {15: 2})],
            ("1", "100"): [beatmapset(2, {})],
            ("2", "0"): [beatmapset(3, {34: 5})],
            ("4", "0"): [beatmapset(4, {17: 1})],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            return httpx.Response(
                200,
                json=beatmapsets.get((params["status"], params["offset"]), []),
            )

        votes = await collect(
            answer_with(handler, MinoMirror()).fetch_votes_on_ranked_beatmaps(),
        )

        self.assertEqual(votes, {1: {15: 2}, 2: {}, 3: {34: 5}, 4: {17: 1}})

    async def test_single_beatmapsets_that_a_mirror_lacks_are_left_out(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            beatmapset_id = int(request.url.path.split("/")[-1])
            if beatmapset_id == 30:
                return httpx.Response(404)
            return httpx.Response(200, json=beatmapset(beatmapset_id, {15: 2}))

        beatmapset_ids = list(range(1, 60))
        for mirror in (NekohaMirror(), MinoMirror()):
            answer_with(handler, mirror)
            votes = await collect(mirror.fetch_votes_on_beatmapsets(beatmapset_ids))
            self.assertEqual(sorted(votes), [n for n in beatmapset_ids if n != 30])

    async def test_unknown_tags_are_not_the_same_as_none(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            beatmapsets = [beatmapset(1, None), beatmapset(2, {})]
            is_first = request.url.params["page"] == "1"
            return httpx.Response(
                200,
                json={"beatmapsets": beatmapsets if is_first else []},
            )

        self.assertEqual(
            await collect(
                answer_with(handler, NekohaMirror()).fetch_votes_on_ranked_beatmaps(),
            ),
            {2: {}},
        )

    async def test_a_failed_page_is_fetched_again(self) -> None:
        requests = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            if requests == 1:
                return httpx.Response(502)
            return httpx.Response(200, json=[])

        self.assertEqual(
            await collect(
                answer_with(handler, MinoMirror()).fetch_votes_on_ranked_beatmaps(),
            ),
            {},
        )
        self.assertEqual(requests, 1 + len(RANKED_STATUSES))

    async def test_a_rate_limit_ends_it_at_once(self) -> None:
        requests = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            return httpx.Response(429)

        with self.assertRaises(httpx.HTTPStatusError):
            await collect(
                answer_with(handler, MinoMirror()).fetch_votes_on_ranked_beatmaps(),
            )
        self.assertEqual(requests, 1)


class AddVotesTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_the_first_mirror_that_knows_a_beatmap_counts(self) -> None:
        async def nekoha() -> AsyncIterator[dict[int, Votes]]:
            yield {1: {15: 3}, 99: {15: 9}}

        async def mino() -> AsyncIterator[dict[int, Votes]]:
            yield {1: {15: 2}, 2: {34: 4}}

        votes: dict[int, Votes] = {}
        await import_beatmap_tags.add_votes(
            "nekoha",
            nekoha(),
            {1: 10, 2: 20, 3: 30},
            votes,
        )
        await import_beatmap_tags.add_votes(
            "mino",
            mino(),
            {1: 10, 2: 20, 3: 30},
            votes,
        )

        self.assertEqual(votes, {1: {15: 3}, 2: {34: 4}})

    async def test_unknown_beatmapsets_are_asked_for_once_and_most_played_first(
        self,
    ) -> None:
        beatmaps = {5: 50, 1: 10, 6: 50, 2: 20, 3: 30}
        self.assertEqual(
            import_beatmap_tags.unknown_beatmapsets(beatmaps, {1: {15: 3}, 6: {}}),
            [50, 20, 30],
        )

    async def test_a_mirror_that_breaks_off_keeps_what_it_returned(self) -> None:
        async def mirror() -> AsyncIterator[dict[int, Votes]]:
            yield {1: {15: 3}}
            raise httpx.ReadTimeout("too slow")

        votes: dict[int, Votes] = {}
        with self.assertLogs(level="ERROR"):
            is_finished = await import_beatmap_tags.add_votes(
                "mirror",
                mirror(),
                {1: 10, 2: 20},
                votes,
            )

        self.assertFalse(is_finished)
        self.assertEqual(votes, {1: {15: 3}})


class StrengthTestCase(unittest.TestCase):
    def test_a_tag_is_weaker_next_to_one_with_more_votes(self) -> None:
        self.assertEqual(strength(10, {15: 10}), 10)
        self.assertEqual(strength(10, {15: 10, 34: 20}), 5)


if __name__ == "__main__":
    unittest.main()
