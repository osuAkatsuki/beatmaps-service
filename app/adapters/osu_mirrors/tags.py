"""What players on osu! say beatmaps are like. Mirrors copy it from the osu! API, in its format.

A mirror that doesn't know a beatmap's tags has null for them, unlike for one without any.
"""

import asyncio
import logging
from typing import Any

import httpx

# The votes for each tag, by its id
Votes = dict[int, int]

ATTEMPTS = 3
TIMEOUT = httpx.Timeout(60.0, connect=5.0)


async def fetch_votes_on_beatmapset(
    http_client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
) -> dict[int, Votes]:
    """The votes on each of its beatmaps. Empty if the mirror doesn't have it."""
    try:
        response = await get(http_client, url, headers=headers)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            return {}
        raise
    return votes_by_beatmap([response.json()])


async def get(
    http_client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str | int] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = await http_client.get(
                url,
                params=params,
                headers=headers,
                timeout=TIMEOUT,
            )
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            # Asking again doesn't help if there's no such thing, or if we asked too much.
            is_refused = (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.is_client_error
            )
            if is_refused or attempt == ATTEMPTS:
                raise
            logging.warning(
                "Failed to fetch tags from a mirror, trying again",
                extra={"url": url, "params": params, "error": repr(exc)},
            )
            await asyncio.sleep(2**attempt)
    raise AssertionError("unreachable")


def votes_by_beatmap(beatmapsets: list[dict[str, Any]]) -> dict[int, Votes]:
    return {
        beatmap["id"]: {tag["tag_id"]: tag["count"] for tag in beatmap["top_tag_ids"]}
        for beatmapset in beatmapsets
        for beatmap in beatmapset["beatmaps"]
        if beatmap.get("top_tag_ids") is not None
    }
