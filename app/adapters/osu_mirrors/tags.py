"""What players on osu! say beatmaps are like, from mirrors, which copy it from the osu! API.

A mirror that doesn't know a beatmap's tags has null for them, unlike for one without any.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app import settings
from app.adapters.osu_mirrors.backends.mino import MinoMirror
from app.adapters.osu_mirrors.backends.nekoha import NekohaMirror

# The votes for each tag, by its id
Votes = dict[int, int]

SETS_PER_PAGE = 100
# About three times as many as there are
MAX_PAGES = 2_000

NEKOHA_CONCURRENT_PAGES = 8
MINO_SECONDS_PER_PAGE = 0.5
# Ranked, approved and loved, which it can only search one at a time
MINO_STATUSES = (1, 2, 4)

ATTEMPTS = 3


async def nekoha_votes(
    http_client: httpx.AsyncClient,
) -> AsyncIterator[dict[int, Votes]]:
    """The votes on every ranked, approved and loved beatmap whose tags Nekoha knows."""

    async def page(number: int) -> list[dict[str, Any]]:
        response = await _get(
            http_client,
            f"{NekohaMirror.base_url}/api/beatmapsets/search",
            params={
                "status": "ranked,approved,loved",
                "sort": "id",
                "order": "asc",
                "page": number,
            },
        )
        beatmapsets: list[dict[str, Any]] = response.json()["beatmapsets"]
        return beatmapsets

    for first in range(1, MAX_PAGES, NEKOHA_CONCURRENT_PAGES):
        pages = await asyncio.gather(
            *(page(number) for number in range(first, first + NEKOHA_CONCURRENT_PAGES)),
        )
        for beatmapsets in pages:
            yield _votes(beatmapsets)
        if not all(pages):
            return
    raise RuntimeError(f"Nekoha has more than {MAX_PAGES} pages")


async def mino_votes(http_client: httpx.AsyncClient) -> AsyncIterator[dict[int, Votes]]:
    """The votes on every ranked, approved and loved beatmap whose tags Mino knows."""
    for status in MINO_STATUSES:
        for page in range(MAX_PAGES):
            response, _ = await asyncio.gather(
                _get(
                    http_client,
                    f"{MinoMirror.base_url}/api/v2/search",
                    params={
                        "q": "",
                        "status": status,
                        "limit": SETS_PER_PAGE,
                        "offset": page * SETS_PER_PAGE,
                    },
                    headers={"x-ratelimit-key": settings.MINO_INCREASED_RATELIMIT_KEY},
                ),
                asyncio.sleep(MINO_SECONDS_PER_PAGE),
            )
            beatmapsets = response.json()
            if not beatmapsets:
                break
            yield _votes(beatmapsets)
        else:
            raise RuntimeError(f"Mino has more than {MAX_PAGES} pages")


async def _get(
    http_client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str | int],
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = await http_client.get(url, params=params, headers=headers)
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            is_rate_limited = (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == httpx.codes.TOO_MANY_REQUESTS
            )
            if is_rate_limited or attempt == ATTEMPTS:
                raise
            logging.warning(
                "Failed to fetch tags from a mirror, trying again",
                extra={"url": url, "params": params, "error": repr(exc)},
            )
            await asyncio.sleep(2**attempt)
    raise AssertionError("unreachable")


def _votes(beatmapsets: list[dict[str, Any]]) -> dict[int, Votes]:
    return {
        beatmap["id"]: {tag["tag_id"]: tag["count"] for tag in beatmap["top_tag_ids"]}
        for beatmapset in beatmapsets
        for beatmap in beatmapset["beatmaps"]
        if beatmap.get("top_tag_ids") is not None
    }
