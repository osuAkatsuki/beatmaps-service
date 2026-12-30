import asyncio
import logging
import re
import time

from app import job_scheduling
from app import state
from app.adapters import aws_s3
from app.adapters import discord_webhooks
from app.adapters import osu_api_v1
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.common_models import GameMode
from app.common_models import RankedStatus
from app.repositories import akatsuki_beatmaps
from app.repositories import unknown_beatmaps
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmapSortBy
from app.repositories.akatsuki_beatmaps import SortOrder
from app.usecases import beatmap_measurements
from app.usecases import osu_files
from app.usecases.beatmap_measurements import Measurements

MD5_PATTERN = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)
IGNORED_BEATMAP_CHARS = dict.fromkeys(map(ord, r':\/*<>?"|'), None)
FROZEN_STATUSES = {RankedStatus.RANKED, RankedStatus.APPROVED, RankedStatus.LOVED}

MAX_REFRESHES_AT_ONCE = 20
REFRESH_TIMEOUT_SECONDS = 60
refreshing_beatmap_ids: set[int] = set()


def _parse_akatsuki_beatmap_from_osu_api_v1_response(
    osu_api_beatmap: osu_api_v1.Beatmap,
    *,
    measurements: Measurements,
) -> AkatsukiBeatmap:
    filename = (
        ("{artist} - {title} ({creator}) [{version}].osu")
        .format(
            artist=osu_api_beatmap.artist,
            title=osu_api_beatmap.title,
            creator=osu_api_beatmap.creator,
            version=osu_api_beatmap.version,
        )
        .translate(IGNORED_BEATMAP_CHARS)
    )

    song_name = (
        ("{artist} - {title} [{version}]")
        .format(
            artist=osu_api_beatmap.artist,
            title=osu_api_beatmap.title,
            version=osu_api_beatmap.version,
        )
        .translate(IGNORED_BEATMAP_CHARS)
    )

    bancho_ranked_status = RankedStatus.from_osu_api(osu_api_beatmap.approved)
    frozen = bancho_ranked_status in FROZEN_STATUSES

    akatsuki_beatmap = AkatsukiBeatmap(
        beatmap_md5=osu_api_beatmap.file_md5,
        beatmap_id=osu_api_beatmap.beatmap_id,
        beatmapset_id=osu_api_beatmap.beatmapset_id,
        song_name=song_name,
        ranked=bancho_ranked_status,
        playcount=0,
        passcount=0,
        mode=osu_api_beatmap.mode,
        od=osu_api_beatmap.diff_overall,
        ar=osu_api_beatmap.diff_approach,
        hit_length=measurements.hit_length,
        total_length=measurements.total_length,
        latest_update=int(time.time()),
        max_combo=measurements.max_combo,
        bpm=round(osu_api_beatmap.bpm),
        file_name=filename,
        ranked_status_freezed=frozen,
        rating=10.0,
        bancho_ranked_status=bancho_ranked_status,
        count_circles=osu_api_beatmap.count_normal,
        count_sliders=osu_api_beatmap.count_slider,
        count_spinners=osu_api_beatmap.count_spinner,
        bancho_creator_id=osu_api_beatmap.creator_id,
        bancho_creator_name=osu_api_beatmap.creator,
        # The circle size of a mania map is its number of keys.
        key_count=(
            round(osu_api_beatmap.diff_size)
            if osu_api_beatmap.mode is GameMode.MANIA
            else None
        ),
    )
    return akatsuki_beatmap


def _is_ranked(status: RankedStatus) -> bool:
    return status in {RankedStatus.RANKED, RankedStatus.APPROVED}


def _choose_status(
    old_beatmap: AkatsukiBeatmap,
    osu_status: RankedStatus,
) -> RankedStatus:
    """Ranked wins over loved, and loved over everything else, whether we or osu! gave the status."""
    our_status = old_beatmap.ranked
    if _is_ranked(our_status):
        return our_status
    if _is_ranked(osu_status):
        return osu_status
    if RankedStatus.LOVED in {our_status, osu_status}:
        return RankedStatus.LOVED
    return our_status if old_beatmap.ranked_status_freezed else osu_status


async def _save_from_osu_api(
    osu_api_beatmap: osu_api_v1.Beatmap,
) -> AkatsukiBeatmap:
    """Saves what osu! says about a beatmap, and keeps what's ours if we already have it."""
    new_beatmap = _parse_akatsuki_beatmap_from_osu_api_v1_response(
        osu_api_beatmap,
        measurements=await beatmap_measurements.measure(osu_api_beatmap),
    )
    osu_status = new_beatmap.ranked

    # Locking a row that doesn't exist would lock the ids around it, which can deadlock.
    if await akatsuki_beatmaps.fetch_one_by_id(new_beatmap.beatmap_id) is None:
        return await akatsuki_beatmaps.create_or_replace(new_beatmap)

    async with state.database.transaction():
        # Its status may have changed while we were waiting for osu!.
        old_beatmap = await akatsuki_beatmaps.fetch_one_by_id_and_lock(
            new_beatmap.beatmap_id,
        )
        if old_beatmap is None:
            return await akatsuki_beatmaps.create_or_replace(new_beatmap)

        if new_beatmap.beatmap_md5 == old_beatmap.beatmap_md5:
            new_beatmap.playcount = old_beatmap.playcount
            new_beatmap.passcount = old_beatmap.passcount
            new_beatmap.rating = old_beatmap.rating
        else:
            logging.info(
                "Replacing old version of beatmap",
                extra={"old_beatmap": old_beatmap.model_dump()},
            )

        new_beatmap.ranked = _choose_status(old_beatmap, osu_status)
        new_beatmap.ranked_status_freezed = (
            old_beatmap.ranked_status_freezed or new_beatmap.ranked in FROZEN_STATUSES
        )
        # REPLACE locks more, and deadlocks with plays that are counted at the same time.
        await akatsuki_beatmaps.update(new_beatmap)

    if new_beatmap.ranked != old_beatmap.ranked:
        discord_webhooks.beatmap_status_changed(
            beatmap=new_beatmap,
            previous_status=old_beatmap.ranked,
        )
    elif new_beatmap.ranked != osu_status and not old_beatmap.ranked_status_freezed:
        discord_webhooks.beatmap_status_kept(
            beatmap=new_beatmap,
            osu_status=osu_status,
        )
    return new_beatmap


async def _update_from_osu_api(old_beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap | None:
    if not old_beatmap.deserves_update:
        return old_beatmap

    try:
        new_osu_api_v1_beatmap = await osu_api_v1.fetch_one_beatmap(
            beatmap_id=old_beatmap.beatmap_id,
        )
        if new_osu_api_v1_beatmap is None:
            # The map has been unsubmitted by the mapper or staff
            # on the official osu! servers. We'll delete it as well.
            logging.info(
                "Deleting unsubmitted beatmap",
                extra={"beatmap": old_beatmap.model_dump()},
            )
            await akatsuki_beatmaps.delete_by_md5(old_beatmap.beatmap_md5)
            await aws_s3.delete_object(osu_files.osu_file_key(old_beatmap.beatmap_id))
            return None
    except OsuApiBackoffError:
        return old_beatmap
    except Exception:
        # TODO: fallback to beatmap mirror
        raise

    # A cached .osu file stays valid until its MD5 stops matching the beatmap's,
    # which osu_files checks when serving it.
    return await _save_from_osu_api(new_osu_api_v1_beatmap)


async def _refresh(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap | None:
    try:
        async with asyncio.timeout(REFRESH_TIMEOUT_SECONDS):
            return await _update_from_osu_api(beatmap)
    except Exception:
        logging.warning(
            "Failed to refresh beatmap (using our copy for now)",
            extra={"beatmap": beatmap.model_dump()},
            exc_info=True,
        )
        return beatmap


def _refresh_in_background(beatmap: AkatsukiBeatmap) -> None:
    """If too many beatmaps are being refreshed, it's left to the next request for this one."""
    if beatmap.beatmap_id in refreshing_beatmap_ids:
        return
    if len(refreshing_beatmap_ids) >= MAX_REFRESHES_AT_ONCE:
        logging.warning(
            "Too many beatmaps are being refreshed",
            extra={"beatmap_id": beatmap.beatmap_id},
        )
        return

    async def refresh() -> None:
        try:
            await _refresh(beatmap)
        finally:
            refreshing_beatmap_ids.discard(beatmap.beatmap_id)

    refreshing_beatmap_ids.add(beatmap.beatmap_id)
    job_scheduling.schedule_job(refresh())


async def _refresh_if_due(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap | None:
    """Asking osu! takes long, so whoever asked for the beatmap gets our copy meanwhile."""
    if beatmap.latest_update == 0:
        # The admin panel took its status away, and wants osu!'s instead.
        return await _refresh(beatmap)

    if beatmap.deserves_update:
        _refresh_in_background(beatmap)
    return beatmap


async def fetch_one_by_id(beatmap_id: int) -> AkatsukiBeatmap | None:
    beatmap = await akatsuki_beatmaps.fetch_one_by_id(beatmap_id)
    if beatmap is None:
        try:
            osu_api_v1_beatmap = await osu_api_v1.fetch_one_beatmap(
                beatmap_id=beatmap_id,
            )
        except OsuApiBackoffError:
            return None

        if osu_api_v1_beatmap is None:
            return None

        return await _save_from_osu_api(osu_api_v1_beatmap)

    return await _refresh_if_due(beatmap)


async def fetch_one_by_md5(beatmap_md5: str) -> AkatsukiBeatmap | None:
    beatmap = await akatsuki_beatmaps.fetch_one_by_md5(beatmap_md5)
    if beatmap is None:
        if not MD5_PATTERN.fullmatch(beatmap_md5):
            return None

        if await unknown_beatmaps.contains(beatmap_md5):
            return None

        try:
            osu_api_v1_beatmap = await osu_api_v1.fetch_one_beatmap(
                beatmap_md5=beatmap_md5,
            )
        except OsuApiBackoffError:
            return None

        if osu_api_v1_beatmap is None:
            await unknown_beatmaps.add(beatmap_md5)
            return None

        return await _save_from_osu_api(osu_api_v1_beatmap)

    return await _refresh_if_due(beatmap)


async def fetch_many(
    *,
    only_custom_ranked: bool = False,
    offset: int = 0,
    limit: int = 50,
    sort_by: AkatsukiBeatmapSortBy = AkatsukiBeatmapSortBy.LATEST_UPDATE,
    sort_order: SortOrder = SortOrder.DESC,
    ranked: list[RankedStatus] | None = None,
    mode: list[GameMode] | None = None,
    bancho_creator_id: int | None = None,
    bancho_creator_name: str | None = None,
) -> list[AkatsukiBeatmap]:
    return await akatsuki_beatmaps.fetch_many(
        only_custom_ranked=only_custom_ranked,
        offset=offset,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
        ranked=ranked,
        mode=mode,
        bancho_creator_id=bancho_creator_id,
        bancho_creator_name=bancho_creator_name,
    )
