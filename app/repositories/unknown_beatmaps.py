"""Remembers which beatmaps osu! doesn't have, so that it isn't asked again each time."""

import logging
from datetime import timedelta

from redis.exceptions import RedisError

from app import state

REMEMBERED_FOR = timedelta(days=1)


def _make_key(beatmap_md5: str) -> str:
    return f"beatmaps-service:unknown_beatmaps:{beatmap_md5}"


async def contains(beatmap_md5: str, /) -> bool:
    """Without Redis, no beatmap is remembered."""
    try:
        return bool(await state.redis.exists(_make_key(beatmap_md5)))
    except RedisError:
        logging.warning("Failed to look up an unknown beatmap in Redis", exc_info=True)
        return False


async def add(beatmap_md5: str, /) -> None:
    try:
        await state.redis.set(_make_key(beatmap_md5), 1, ex=REMEMBERED_FOR)
    except RedisError:
        logging.warning("Failed to remember an unknown beatmap in Redis", exc_info=True)
