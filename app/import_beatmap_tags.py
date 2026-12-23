"""Imports which tags osu!'s players voted for on beatmaps, such as "skillset/tech", for the
website's search.

The votes come from two mirrors that copy them from osu!, because osu!'s own API only returns them
for one beatmapset at a time. If a mirror fails, nothing is saved, and the last import's votes stay.
"""

import asyncio
import logging
from dataclasses import dataclass

import httpx
from databases import Database
from pydantic import BaseModel

from app import logger
from app import settings
from app.adapters import mysql
from app.adapters.osu_api_v2 import api as osu_api_v2
from app.adapters.osu_api_v2.models import Tag
from app.adapters.osu_mirrors.backends.mino import MinoMirror
from app.adapters.osu_mirrors.backends.nekoha import NekohaMirror

# Almost three times as many as either mirror has
MAX_SEARCH_PAGES = 2_000
SECONDS_BEFORE_RETRIES = (2, 4)

BEATMAPS_PER_TRANSACTION = 1_000

# Nekoha has no rate limit, and its owner allows us to ask as much as we like.
NEKOHA_CONCURRENT_REQUESTS = 24

# Mino allows 1,200 requests a minute, which the osu! client's downloads count towards too.
MINO_SECONDS_BETWEEN_REQUESTS = 0.5
MINO_MAX_BEATMAPSETS_FETCHED_BY_ID = 1_000
MINO_SEARCH_PAGE_SIZE = 100
MINO_RANKED_STATUS = 1
MINO_APPROVED_STATUS = 2
MINO_LOVED_STATUS = 4

# The number of votes for each tag, by the tag's id
Votes = dict[int, int]


@dataclass
class SearchableBeatmap:
    beatmap_id: int
    beatmapset_id: int


class MirroredTagVotes(BaseModel):
    tag_id: int
    count: int


class MirroredBeatmap(BaseModel):
    id: int
    # None if the mirror hasn't copied them, unlike for a beatmap without votes
    top_tag_ids: list[MirroredTagVotes] | None


class MirroredBeatmapset(BaseModel):
    beatmaps: list[MirroredBeatmap]


class NekohaSearchResponse(BaseModel):
    beatmapsets: list[MirroredBeatmapset]


async def main() -> None:
    logger.configure_logging()

    async with Database(
        url=mysql.create_dsn(
            driver="aiomysql",
            username=settings.DB_USER,
            password=settings.DB_PASS,
            host=settings.DB_HOST,
            port=settings.DB_PORT,
            database=settings.DB_NAME,
        ),
    ) as database:
        beatmaps = await fetch_searchable_beatmaps_by_playcount(database)
        tags = await osu_api_v2.get_tags()
        votes = await fetch_votes_from_mirrors(beatmaps)
        await save_tags(database, tags)
        await save_votes(database, votes)

    logging.info(
        "Imported the tags of beatmaps",
        extra={
            "beatmaps": len(beatmaps),
            "beatmaps_with_known_votes": len(votes),
            "beatmaps_with_votes": sum(bool(v) for v in votes.values()),
        },
    )


async def fetch_searchable_beatmaps_by_playcount(
    database: Database,
) -> list[SearchableBeatmap]:
    rows = await database.fetch_all(
        """\
        SELECT beatmap_id, beatmapset_id
        FROM beatmaps
        WHERE ranked IN (2, 3, 5)
        ORDER BY playcount DESC
        """,
    )
    return [SearchableBeatmap(row["beatmap_id"], row["beatmapset_id"]) for row in rows]


async def fetch_votes_from_mirrors(
    beatmaps: list[SearchableBeatmap],
) -> dict[int, Votes]:
    """The votes on each beatmap that a mirror knows them of. Nekoha's count if both do."""
    async with (
        mirror_client(NekohaMirror.base_url) as nekoha,
        mirror_client(
            MinoMirror.base_url,
            headers={"x-ratelimit-key": settings.MINO_INCREASED_RATELIMIT_KEY},
        ) as mino,
    ):
        async with asyncio.TaskGroup() as searches:
            nekoha_search = searches.create_task(
                fetch_votes_on_ranked_beatmaps_from_nekoha(nekoha),
            )
            mino_search = searches.create_task(
                fetch_votes_on_ranked_beatmaps_from_mino(mino),
            )
        votes = mino_search.result() | nekoha_search.result()

        # Those are only what's ranked or loved on osu!, not what only is on Akatsuki.
        missing_ids = beatmapsets_without_known_votes(beatmaps, votes)
        nekoha_votes = await fetch_votes_on_beatmapsets_from_nekoha(nekoha, missing_ids)
        votes = nekoha_votes | votes

        missing_ids = beatmapsets_without_known_votes(beatmaps, votes)
        most_played_ids = missing_ids[:MINO_MAX_BEATMAPSETS_FETCHED_BY_ID]
        mino_votes = await fetch_votes_on_beatmapsets_from_mino(mino, most_played_ids)
        votes = mino_votes | votes

    searchable_ids = {beatmap.beatmap_id for beatmap in beatmaps}
    return {
        beatmap_id: beatmap_votes
        for beatmap_id, beatmap_votes in votes.items()
        if beatmap_id in searchable_ids
    }


def beatmapsets_without_known_votes(
    beatmaps: list[SearchableBeatmap],
    votes: dict[int, Votes],
) -> list[int]:
    """The beatmapsets that such a beatmap is in, in the order of the beatmaps."""
    return list(
        dict.fromkeys(
            beatmap.beatmapset_id
            for beatmap in beatmaps
            if beatmap.beatmap_id not in votes
        ),
    )


def votes_by_beatmap(beatmapsets: list[MirroredBeatmapset]) -> dict[int, Votes]:
    return {
        beatmap.id: {tag.tag_id: tag.count for tag in beatmap.top_tag_ids}
        for beatmapset in beatmapsets
        for beatmap in beatmapset.beatmaps
        if beatmap.top_tag_ids is not None
    }


async def fetch_votes_on_ranked_beatmaps_from_nekoha(
    nekoha: httpx.AsyncClient,
) -> dict[int, Votes]:
    votes: dict[int, Votes] = {}
    for page in range(1, MAX_SEARCH_PAGES + 1):
        response = await get_with_retries(
            nekoha,
            "/api/beatmapsets/search",
            params={
                "status": "ranked,approved,loved",
                "sort": "id",
                "order": "asc",
                "page": page,
            },
        )
        response.raise_for_status()
        beatmapsets = NekohaSearchResponse.model_validate(response.json()).beatmapsets
        if not beatmapsets:
            return votes
        votes |= votes_by_beatmap(beatmapsets)

    raise RuntimeError(f"Nekoha has more than {MAX_SEARCH_PAGES} pages")


async def fetch_votes_on_ranked_beatmaps_from_mino(
    mino: httpx.AsyncClient,
) -> dict[int, Votes]:
    return (
        await fetch_votes_by_status_from_mino(mino, MINO_RANKED_STATUS)
        | await fetch_votes_by_status_from_mino(mino, MINO_APPROVED_STATUS)
        | await fetch_votes_by_status_from_mino(mino, MINO_LOVED_STATUS)
    )


async def fetch_votes_by_status_from_mino(
    mino: httpx.AsyncClient,
    status: int,
) -> dict[int, Votes]:
    votes: dict[int, Votes] = {}
    for page in range(MAX_SEARCH_PAGES):
        response = await get_with_retries(
            mino,
            "/api/v2/search",
            params={
                "q": "",
                "status": status,
                "limit": MINO_SEARCH_PAGE_SIZE,
                "offset": page * MINO_SEARCH_PAGE_SIZE,
            },
        )
        response.raise_for_status()
        beatmapsets = [MirroredBeatmapset.model_validate(b) for b in response.json()]
        if not beatmapsets:
            return votes
        votes |= votes_by_beatmap(beatmapsets)
        await asyncio.sleep(MINO_SECONDS_BETWEEN_REQUESTS)

    raise RuntimeError(f"Mino has more than {MAX_SEARCH_PAGES} pages")


async def fetch_votes_on_beatmapsets_from_nekoha(
    nekoha: httpx.AsyncClient,
    beatmapset_ids: list[int],
) -> dict[int, Votes]:
    request_slots = asyncio.Semaphore(NEKOHA_CONCURRENT_REQUESTS)

    async def fetch(beatmapset_id: int) -> MirroredBeatmapset | None:
        async with request_slots:
            return await fetch_beatmapset(nekoha, f"/api/beatmapsets/{beatmapset_id}")

    beatmapsets = await asyncio.gather(
        *(fetch(beatmapset_id) for beatmapset_id in beatmapset_ids),
    )
    return votes_by_beatmap([b for b in beatmapsets if b is not None])


async def fetch_votes_on_beatmapsets_from_mino(
    mino: httpx.AsyncClient,
    beatmapset_ids: list[int],
) -> dict[int, Votes]:
    votes: dict[int, Votes] = {}
    for beatmapset_id in beatmapset_ids:
        beatmapset = await fetch_beatmapset(mino, f"/api/v2/s/{beatmapset_id}")
        if beatmapset is not None:
            votes |= votes_by_beatmap([beatmapset])
        await asyncio.sleep(MINO_SECONDS_BETWEEN_REQUESTS)
    return votes


async def fetch_beatmapset(
    mirror: httpx.AsyncClient,
    path: str,
) -> MirroredBeatmapset | None:
    response = await get_with_retries(mirror, path)
    if response.status_code == httpx.codes.NOT_FOUND:
        return None
    response.raise_for_status()
    return MirroredBeatmapset.model_validate(response.json())


def mirror_client(
    base_url: str,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        headers={"User-Agent": "Akatsuki-Beatmaps-Service/1.0", **(headers or {})},
        timeout=httpx.Timeout(60.0, connect=5.0),
    )


async def get_with_retries(
    mirror: httpx.AsyncClient,
    path: str,
    params: dict[str, str | int] | None = None,
) -> httpx.Response:
    """Tries again if there's no answer or a server error, but not if the mirror refuses."""
    for seconds_before_retry in SECONDS_BEFORE_RETRIES:
        try:
            response = await mirror.get(path, params=params)
            if not response.is_server_error:
                return response
            error = f"status {response.status_code}"
        except httpx.TransportError as exc:
            error = repr(exc)

        logging.warning(
            "A request to a mirror failed, trying again",
            extra={"mirror": str(mirror.base_url), "path": path, "error": error},
        )
        await asyncio.sleep(seconds_before_retry)

    return await mirror.get(path, params=params)


async def save_tags(database: Database, tags: list[Tag]) -> None:
    await database.execute_many(
        """\
        INSERT INTO osu_tags (id, name, description)
        VALUES (:id, :name, :description)
        ON DUPLICATE KEY UPDATE name = :name, description = :description
        """,
        [tag.model_dump() for tag in tags],
    )


async def save_votes(database: Database, votes: dict[int, Votes]) -> None:
    beatmap_ids = list(votes)
    for start in range(0, len(beatmap_ids), BEATMAPS_PER_TRANSACTION):
        batch = beatmap_ids[start : start + BEATMAPS_PER_TRANSACTION]
        await replace_votes(
            database,
            {beatmap_id: votes[beatmap_id] for beatmap_id in batch},
        )


async def replace_votes(database: Database, votes: dict[int, Votes]) -> None:
    """Leaves those on any other beatmaps as they are."""
    async with database.transaction():
        await database.execute_many(
            "DELETE FROM beatmap_tags WHERE beatmap_id = :beatmap_id",
            [{"beatmap_id": beatmap_id} for beatmap_id in votes],
        )
        await database.execute_many(
            """\
            INSERT INTO beatmap_tags (beatmap_id, tag_id, votes, strength)
            VALUES (:beatmap_id, :tag_id, :votes, :strength)
            """,
            [
                {
                    "beatmap_id": beatmap_id,
                    "tag_id": tag_id,
                    "votes": count,
                    "strength": tag_strength(count, beatmap_votes),
                }
                for beatmap_id, beatmap_votes in votes.items()
                for tag_id, count in beatmap_votes.items()
            ],
        )


def tag_strength(count: int, beatmap_votes: Votes) -> float:
    """How well a tag describes a beatmap: with many votes, and more than the other tags."""
    return round(count**2 / max(beatmap_votes.values()), 3)


if __name__ == "__main__":
    asyncio.run(main())
