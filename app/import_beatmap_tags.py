"""Imports what players on osu! say beatmaps are like, for the website's search by style.

The votes come from mirrors, to spare the osu! API, which has no way to ask for many beatmaps at
once. It's only asked for the names of the tags. A beatmap that no mirror knows the tags of keeps
those it has, so an import that a mirror breaks off can only be less fresh.
"""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator

import httpx
from databases import Database

from app import logger
from app import settings
from app.adapters import mysql
from app.adapters.osu_api_v2 import api as osu_api_v2
from app.adapters.osu_mirrors.tags import Votes
from app.adapters.osu_mirrors.tags import mino_votes
from app.adapters.osu_mirrors.tags import mino_votes_on_sets
from app.adapters.osu_mirrors.tags import nekoha_votes
from app.adapters.osu_mirrors.tags import nekoha_votes_on_sets
from app.repositories import beatmap_tags

BEATMAPS_PER_WRITE = 1_000
# It has a rate limit. The most played ones are also those that most likely have tags.
MAX_SINGLE_SETS_OF_MINO = 1_000


async def main() -> int:
    logger.configure_logging()
    async with (
        Database(
            url=mysql.create_dsn(
                driver="aiomysql",
                username=settings.DB_USER,
                password=settings.DB_PASS,
                host=settings.DB_HOST,
                port=settings.DB_PORT,
                database=settings.DB_NAME,
            ),
        ) as database,
        httpx.AsyncClient(
            headers={"User-Agent": "Akatsuki-Beatmaps-Service/1.0"},
            timeout=httpx.Timeout(60.0, connect=5.0),
        ) as http_client,
    ):
        await beatmap_tags.store_tags(database, await osu_api_v2.get_tags())

        beatmaps = await beatmap_tags.fetch_searchable_beatmaps(database)
        votes: dict[int, Votes] = {}

        # The first one that knows a beatmap's tags counts. The searches only find what's ranked or
        # loved on osu!, so the beatmapsets that only are here have to be asked for one by one.
        finished = [
            await add_votes("nekoha", nekoha_votes(http_client), beatmaps, votes),
            await add_votes("mino", mino_votes(http_client), beatmaps, votes),
            await add_votes(
                "nekoha",
                nekoha_votes_on_sets(http_client, unknown_beatmapsets(beatmaps, votes)),
                beatmaps,
                votes,
            ),
            await add_votes(
                "mino",
                mino_votes_on_sets(
                    http_client,
                    unknown_beatmapsets(beatmaps, votes)[:MAX_SINGLE_SETS_OF_MINO],
                ),
                beatmaps,
                votes,
            ),
        ]

        known_beatmap_ids = sorted(votes)
        changed = 0
        for start in range(0, len(known_beatmap_ids), BEATMAPS_PER_WRITE):
            changed += await beatmap_tags.store_votes(
                database,
                {
                    beatmap_id: votes[beatmap_id]
                    for beatmap_id in known_beatmap_ids[
                        start : start + BEATMAPS_PER_WRITE
                    ]
                },
            )

    logging.info(
        "Imported the tags of beatmaps",
        extra={
            "beatmaps": len(beatmaps),
            "beatmaps_known": len(votes),
            "beatmaps_with_tags": sum(bool(tags) for tags in votes.values()),
            "beatmaps_changed": changed,
        },
    )
    return 0 if all(finished) else 1


def unknown_beatmapsets(
    beatmaps: dict[int, int],
    votes: dict[int, Votes],
) -> list[int]:
    """Those with a beatmap that nobody knew the tags of, the most played ones first."""
    return list(
        dict.fromkeys(
            beatmapset_id
            for beatmap_id, beatmapset_id in beatmaps.items()
            if beatmap_id not in votes
        ),
    )


async def add_votes(
    mirror: str,
    pages: AsyncIterator[dict[int, Votes]],
    beatmaps: dict[int, int],
    votes: dict[int, Votes],
) -> bool:
    """Adds the votes on those of the beatmaps that have none yet. Returns whether it got all pages."""
    count_before = len(votes)
    is_finished = True
    try:
        async for page in pages:
            for beatmap_id, beatmap_votes in page.items():
                if beatmap_id in beatmaps:
                    votes.setdefault(beatmap_id, beatmap_votes)
    except Exception:
        logging.exception(
            "A mirror broke off the import of tags",
            extra={"mirror": mirror},
        )
        is_finished = False
    logging.info(
        "Fetched the tags of beatmaps from a mirror",
        extra={"mirror": mirror, "beatmaps_added": len(votes) - count_before},
    )
    return is_finished


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
