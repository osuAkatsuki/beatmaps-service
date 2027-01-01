"""Saves everything osu! says about the beatmapsets that we have saved less of.

Nekoha's copies of 100 sets come with one request, so osu! is only asked about sets that Nekoha has
in another version than we do, or not at all. It can be stopped and started again at any time: it
only looks at what is still missing. Sets that stay incomplete are logged, and tried again by its
next run. Among them are those with a beatmap that osu! no longer has, but that was played here or
has a status from us, since this never deletes one.
"""

import asyncio
import logging
import re
from collections import defaultdict
from typing import Any

import httpx
from databases import Database
from pydantic import ValidationError

from app import job_scheduling
from app import logger
from app import settings
from app import state
from app.adapters import mysql
from app.adapters import osu_api_v1
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.adapters.osu_api_v2.models import BeatmapExtended
from app.adapters.osu_api_v2.models import BeatmapsetExtended
from app.adapters.osu_mirrors.backends.nekoha import NekohaMirror
from app.common_models import GameMode
from app.import_beatmap_tags import NEKOHA_MAX_BEATMAPSETS_PER_REQUEST
from app.import_beatmap_tags import get_with_retries
from app.import_beatmap_tags import mirror_client
from app.repositories import beatmapsets
from app.repositories.beatmapsets import Beatmapset
from app.usecases import akatsuki_beatmaps
from app.usecases.akatsuki_beatmaps import CHARS_NOT_IN_FILE_NAMES

# A fifth of what osu! allows us, since players need the rest
SECONDS_BETWEEN_OSU_REQUESTS = 0.5
SETS_SAVED_AT_ONCE = 8
ATTEMPTS_TO_ASK_OSU = 5
SECONDS_BEFORE_ASKING_OSU_AGAIN = 60

# osu!'s newer API, which Nekoha copies, adds it to the names of mania maps.
KEY_COUNT_PREFIX = re.compile(r"^\[\d+K\] ")

osu_request_lock = asyncio.Lock()


async def pace_osu_requests(_: httpx.Request) -> None:
    async with osu_request_lock:
        await asyncio.sleep(SECONDS_BETWEEN_OSU_REQUESTS)


async def main() -> None:
    logger.configure_logging()
    osu_api_v1.osu_api_v1_http_client.event_hooks = {"request": [pace_osu_requests]}

    async with Database(
        url=mysql.create_dsn(
            driver="aiomysql",
            username=settings.DB_USER,
            password=settings.DB_PASS,
            host=settings.DB_HOST,
            port=settings.DB_PORT,
            database=settings.DB_NAME,
        ),
    ) as state.database:
        async with mirror_client(NekohaMirror.base_url) as nekoha:
            await backfill(nekoha)
        await job_scheduling.await_running_jobs(timeout=60)


async def backfill(nekoha: httpx.AsyncClient) -> None:
    last_id = 0
    saved_from_nekoha = asked_osu = incomplete = 0
    while beatmapset_ids := await fetch_next_beatmapset_ids(after=last_id):
        last_id = beatmapset_ids[-1]
        unsaved_ids = await leave_out_saved(beatmapset_ids)
        if not unsaved_ids:
            continue
        left_for_osu = await save_from_nekoha(nekoha, unsaved_ids)
        for start in range(0, len(left_for_osu), SETS_SAVED_AT_ONCE):
            group = left_for_osu[start : start + SETS_SAVED_AT_ONCE]
            are_complete = await asyncio.gather(*map(save_from_osu, group))
            incomplete += are_complete.count(False)

        saved_from_nekoha += len(unsaved_ids) - len(left_for_osu)
        asked_osu += len(left_for_osu)
        logging.info(
            "Backfilling beatmapsets",
            extra={
                "last_beatmapset_id": last_id,
                "saved_from_nekoha": saved_from_nekoha,
                "asked_osu": asked_osu,
                "incomplete": incomplete,
            },
        )


async def fetch_next_beatmapset_ids(*, after: int) -> list[int]:
    recs = await state.database.fetch_all(
        """\
        SELECT DISTINCT beatmapset_id
        FROM beatmaps
        WHERE beatmapset_id > :after
        ORDER BY beatmapset_id
        LIMIT :limit
        """,
        {"after": after, "limit": NEKOHA_MAX_BEATMAPSETS_PER_REQUEST},
    )
    return [rec["beatmapset_id"] for rec in recs]


async def leave_out_saved(beatmapset_ids: list[int]) -> list[int]:
    recs = await state.database.fetch_all(
        f"""\
        SELECT beatmapset_id
        FROM beatmapsets
        WHERE beatmapset_id IN ({",".join(map(str, beatmapset_ids))})
        """,
    )
    saved_ids = {rec["beatmapset_id"] for rec in recs}
    return [id for id in beatmapset_ids if id not in saved_ids]


async def save_from_nekoha(
    nekoha: httpx.AsyncClient,
    beatmapset_ids: list[int],
) -> list[int]:
    """Returns the ids of the sets that have to come from osu! instead."""
    ours = await fetch_our_beatmaps(beatmapset_ids)
    saved_ids: set[int] = set()
    for copy in await fetch_copies(nekoha, beatmapset_ids):
        beatmaps = match_beatmaps(copy, ours[copy.id])
        genre_id = copy.genre.id if copy.genre else None
        language_id = copy.language.id if copy.language else None
        if beatmaps is None or genre_id is None or language_id is None:
            continue
        beatmapset = Beatmapset(
            beatmapset_id=copy.id,
            artist=copy.artist,
            title=copy.title,
            artist_unicode=copy.artist_unicode,
            title_unicode=copy.title_unicode,
            creator_id=copy.user_id,
            creator_name=copy.creator,
            source=copy.source,
            tags=copy.tags,
            genre_id=genre_id,
            language_id=language_id,
            has_video=copy.video,
            has_storyboard=copy.storyboard,
            favourite_count=copy.favourite_count,
            osu_status=copy.ranked,
            submitted_at=copy.submitted_date,
            updated_at=copy.last_updated,
            ranked_at=copy.ranked_date,
        )
        async with state.database.transaction():
            await complete_beatmaps(beatmaps)
            await beatmapsets.save(beatmapset)
        saved_ids.add(copy.id)
    return [id for id in beatmapset_ids if id not in saved_ids]


async def fetch_our_beatmaps(
    beatmapset_ids: list[int],
) -> dict[int, dict[int, tuple[str, str]]]:
    """The md5 and the song name of each beatmap, by its id and that of its set."""
    recs = await state.database.fetch_all(
        f"""\
        SELECT beatmapset_id, beatmap_id, beatmap_md5, song_name
        FROM beatmaps
        WHERE beatmapset_id IN ({",".join(map(str, beatmapset_ids))})
        """,
    )
    ours: dict[int, dict[int, tuple[str, str]]] = defaultdict(dict)
    for rec in recs:
        ours[rec["beatmapset_id"]][rec["beatmap_id"]] = (
            rec["beatmap_md5"],
            rec["song_name"],
        )
    return ours


async def fetch_copies(
    nekoha: httpx.AsyncClient,
    beatmapset_ids: list[int],
) -> list[BeatmapsetExtended]:
    response = await get_with_retries(
        nekoha,
        f"/api/beatmapsets/{','.join(map(str, beatmapset_ids))}",
    )
    response.raise_for_status()
    copies: list[BeatmapsetExtended] = []
    for copy in response.json()["beatmapsets"]:
        try:
            copies.append(BeatmapsetExtended.model_validate(copy))
        except ValidationError:
            logging.warning(
                "Can't read Nekoha's copy of a beatmapset",
                extra={"beatmapset_id": copy.get("id")},
                exc_info=True,
            )
    return copies


def match_beatmaps(
    copy: BeatmapsetExtended,
    ours: dict[int, tuple[str, str]],
) -> list[dict[str, Any]] | None:
    """What to save of each beatmap, or None if we don't have exactly these, in these versions."""
    copied_beatmaps = copy.beatmaps or []
    if {beatmap.id for beatmap in copied_beatmaps} != ours.keys():
        return None

    values: list[dict[str, Any]] = []
    for beatmap in copied_beatmaps:
        our_md5, our_song_name = ours[beatmap.id]
        difficulty_name = match_difficulty_name(copy, beatmap, our_song_name)
        if beatmap.checksum != our_md5 or difficulty_name is None:
            return None
        values.append(
            {
                "beatmap_id": beatmap.id,
                "beatmap_md5": our_md5,
                "song_name": f"{copy.artist} - {copy.title} [{difficulty_name}]",
                "difficulty_name": difficulty_name,
                "cs": beatmap.cs,
                "hp": beatmap.drain,
                "stars": beatmap.difficulty_rating,
                "exact_bpm": beatmap.bpm,
                "osu_play_count": beatmap.playcount,
                "osu_pass_count": beatmap.passcount,
            },
        )
    return values


def match_difficulty_name(
    copy: BeatmapsetExtended,
    beatmap: BeatmapExtended,
    our_song_name: str,
) -> str | None:
    """The name of the difficulty without what osu! added to it, or None if ours is another one.

    Ours can lack the characters that the names of files can't have.
    """
    names = [beatmap.version]
    if beatmap.mode_int == GameMode.MANIA:
        names.append(KEY_COUNT_PREFIX.sub("", beatmap.version))
    for name in names:
        song_name = f"{copy.artist} - {copy.title} [{name}]"
        if our_song_name in (song_name, song_name.translate(CHARS_NOT_IN_FILE_NAMES)):
            return name
    return None


async def complete_beatmaps(beatmaps: list[dict[str, Any]]) -> None:
    """Leaves those that were saved again in the meantime as they are."""
    await state.database.execute_many(
        """\
        UPDATE beatmaps
        SET song_name = :song_name, difficulty_name = :difficulty_name,
            cs = :cs, hp = :hp, stars = :stars, exact_bpm = :exact_bpm,
            osu_play_count = :osu_play_count, osu_pass_count = :osu_pass_count
        WHERE beatmap_id = :beatmap_id AND beatmap_md5 = :beatmap_md5
        AND difficulty_name IS NULL
        """,
        beatmaps,
    )


async def save_from_osu(beatmapset_id: int) -> bool:
    """Whether we have everything about the set now.

    Raises OsuApiBackoffError if osu! can't be asked for minutes.
    """
    is_complete = False
    for attempt in range(1, ATTEMPTS_TO_ASK_OSU + 1):
        try:
            is_complete = await akatsuki_beatmaps.save_beatmapset(beatmapset_id)
            break
        except OsuApiBackoffError:
            if attempt == ATTEMPTS_TO_ASK_OSU:
                raise
            await asyncio.sleep(SECONDS_BEFORE_ASKING_OSU_AGAIN)
        except Exception:
            logging.warning(
                "Failed to save a beatmapset",
                extra={"beatmapset_id": beatmapset_id},
                exc_info=True,
            )
            break

    if not is_complete:
        logging.warning(
            "A beatmapset is still incomplete",
            extra={"beatmapset_id": beatmapset_id},
        )
    return is_complete


if __name__ == "__main__":
    asyncio.run(main())
