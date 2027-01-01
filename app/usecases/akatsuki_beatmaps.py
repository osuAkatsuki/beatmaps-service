import asyncio
import logging
import re
import time

from app import job_scheduling
from app import state
from app.adapters import discord_webhooks
from app.adapters import osu_api_v1
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.common_models import GameMode
from app.common_models import RankedStatus
from app.repositories import akatsuki_beatmaps
from app.repositories import beatmap_stars
from app.repositories import stored_osu_files
from app.repositories import unknown_beatmaps
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmapSortBy
from app.repositories.akatsuki_beatmaps import OsuData
from app.repositories.akatsuki_beatmaps import SortOrder
from app.usecases import beatmap_measurements
from app.usecases.beatmap_measurements import Measurements
from app.usecases.beatmap_measurements import UnknownMaxComboError

MD5_PATTERN = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)
# What Windows doesn't allow in the name of a file
CHARS_NOT_IN_FILE_NAMES = dict.fromkeys(map(ord, r':\/*<>?"|'), None)
FROZEN_STATUSES = {RankedStatus.RANKED, RankedStatus.APPROVED, RankedStatus.LOVED}

REFRESH_TIMEOUT_SECONDS = 60

MAX_SETS_SAVED_AT_ONCE = 20
# Each beatmap's .osu file may have to be downloaded, and some sets have more than 100.
SAVE_SET_TIMEOUT_SECONDS = 5 * 60
saving_beatmapset_ids: set[int] = set()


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
        .translate(CHARS_NOT_IN_FILE_NAMES)
    )

    song_name = (
        f"{osu_api_beatmap.artist} - {osu_api_beatmap.title}"
        f" [{osu_api_beatmap.version}]"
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
        latest_update=osu_api_beatmap.received_at,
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
        is_set_complete=False,
        osu_data=OsuData(
            difficulty_name=osu_api_beatmap.version,
            cs=osu_api_beatmap.diff_size,
            hp=osu_api_beatmap.diff_drain,
            exact_bpm=osu_api_beatmap.bpm,
            bancho_api_status=osu_api_beatmap.approved,
            artist=osu_api_beatmap.artist,
            title=osu_api_beatmap.title,
            artist_unicode=osu_api_beatmap.artist_unicode,
            title_unicode=osu_api_beatmap.title_unicode,
            source=osu_api_beatmap.source,
            tags=osu_api_beatmap.tags,
            genre_id=osu_api_beatmap.genre_id,
            language_id=osu_api_beatmap.language_id,
            has_video=bool(osu_api_beatmap.video),
            has_storyboard=bool(osu_api_beatmap.storyboard),
            bancho_submitted_at=osu_api_beatmap.submit_date,
            bancho_updated_at=osu_api_beatmap.last_update,
            bancho_ranked_at=osu_api_beatmap.approved_date,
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


async def _create(beatmap: AkatsukiBeatmap, *, stars: float) -> AkatsukiBeatmap:
    beatmap = await akatsuki_beatmaps.create_or_replace(beatmap)
    await beatmap_stars.save(
        beatmap.beatmap_id,
        beatmap_md5=beatmap.beatmap_md5,
        stars=stars,
    )
    return beatmap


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
        return await _create(new_beatmap, stars=osu_api_beatmap.difficultyrating)

    async with state.database.transaction():
        # Its status may have changed while we were waiting for osu!.
        old_beatmap = await akatsuki_beatmaps.fetch_one_by_id_and_lock(
            new_beatmap.beatmap_id,
        )
        if old_beatmap is None:
            return await _create(new_beatmap, stars=osu_api_beatmap.difficultyrating)
        if old_beatmap.latest_update > new_beatmap.latest_update:
            # Somebody saved a newer answer from osu! meanwhile.
            return old_beatmap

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
        await beatmap_stars.save(
            new_beatmap.beatmap_id,
            beatmap_md5=new_beatmap.beatmap_md5,
            stars=osu_api_beatmap.difficultyrating,
        )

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


async def _update_from_osu_api(
    old_beatmap: AkatsukiBeatmap,
) -> AkatsukiBeatmap | None:
    osu_api_beatmap = await osu_api_v1.fetch_one_beatmap(
        beatmap_id=old_beatmap.beatmap_id,
    )
    if osu_api_beatmap is None:
        # The map has been unsubmitted by the mapper or staff
        # on the official osu! servers. We'll delete it as well.
        logging.info(
            "Deleting unsubmitted beatmap",
            extra={"beatmap": old_beatmap.model_dump()},
        )
        await akatsuki_beatmaps.delete_by_md5(old_beatmap.beatmap_md5)
        await stored_osu_files.delete(old_beatmap.beatmap_id)
        return None

    # A cached .osu file stays valid until its MD5 stops matching the beatmap's,
    # which osu_files checks when serving it.
    return await _save_from_osu_api(osu_api_beatmap)


async def _refresh(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap | None:
    try:
        async with asyncio.timeout(REFRESH_TIMEOUT_SECONDS):
            return await _update_from_osu_api(beatmap)
    except OsuApiBackoffError:
        return beatmap
    except Exception:
        logging.warning(
            "Failed to refresh beatmap (using our copy for now)",
            extra={"beatmap": beatmap.model_dump()},
            exc_info=True,
        )
        return beatmap


async def save_beatmapset(
    beatmapset_id: int,
    *,
    looked_up_id: int | None = None,
) -> bool:
    """Saves what osu! says about a set and all of its beatmaps.

    Beatmaps that osu! no longer has are deleted, but not if they were played here or have a
    status from us, unless it's the one that a player looked up.

    Returns whether we have everything about all of them now.
    """
    started_at = int(time.time())
    osu_api_beatmaps = await osu_api_v1.fetch_beatmapset(beatmapset_id)
    osu_ids = {beatmap.beatmap_id for beatmap in osu_api_beatmaps}
    our_beatmaps = await akatsuki_beatmaps.fetch_all_by_set(beatmapset_id)
    our_ids = {beatmap.beatmap_id for beatmap in our_beatmaps}
    if not osu_ids <= our_ids:
        await akatsuki_beatmaps.update_is_set_complete(beatmapset_id, is_complete=False)

    are_saved = [await _save_one_of_set(beatmap) for beatmap in osu_api_beatmaps]
    for beatmap in our_beatmaps:
        if beatmap.beatmap_id in osu_ids:
            continue
        is_ours_too = beatmap.playcount > 0 or beatmap.ranked_status_freezed
        if is_ours_too and beatmap.beatmap_id != looked_up_id:
            # Not due again at once, but older than the beatmaps that osu! still has.
            await akatsuki_beatmaps.update_latest_update(
                beatmap.beatmap_id,
                latest_update=started_at - 1,
            )
        else:
            await _update_from_osu_api(beatmap)

    our_beatmaps = await akatsuki_beatmaps.fetch_all_by_set(beatmapset_id)
    if not osu_api_beatmaps:
        return not our_beatmaps
    if (
        not all(are_saved)
        or any(beatmap.osu_data is None for beatmap in our_beatmaps)
        # Added meanwhile, so there may be more of them that osu! didn't tell us about.
        or any(beatmap.beatmap_id not in osu_ids | our_ids for beatmap in our_beatmaps)
    ):
        return False

    await akatsuki_beatmaps.update_is_set_complete(beatmapset_id, is_complete=True)
    return True


async def _save_one_of_set(osu_api_beatmap: osu_api_v1.Beatmap) -> bool:
    if await _fetch_other_with_same_md5(osu_api_beatmap) is not None:
        return False
    try:
        await _save_from_osu_api(osu_api_beatmap)
    except UnknownMaxComboError:
        return False
    return True


async def _fetch_other_with_same_md5(
    osu_api_beatmap: osu_api_v1.Beatmap,
) -> AkatsukiBeatmap | None:
    """We can only have one beatmap with an md5, and saving the new one would delete this."""
    beatmap = await akatsuki_beatmaps.fetch_one_by_md5(osu_api_beatmap.file_md5)
    if beatmap is None or beatmap.beatmap_id == osu_api_beatmap.beatmap_id:
        return None
    logging.warning(
        "Another beatmap has the same md5",
        extra={
            "beatmap_id": osu_api_beatmap.beatmap_id,
            "other_beatmap_id": beatmap.beatmap_id,
        },
    )
    return beatmap


def save_beatmapset_in_background(
    beatmapset_id: int,
    *,
    looked_up_id: int | None = None,
) -> None:
    """If too many sets are being saved, it's left to the next request for this one."""
    if beatmapset_id in saving_beatmapset_ids:
        return
    if len(saving_beatmapset_ids) >= MAX_SETS_SAVED_AT_ONCE:
        logging.warning(
            "Too many beatmapsets are being saved",
            extra={"beatmapset_id": beatmapset_id},
        )
        return

    async def save() -> None:
        try:
            async with asyncio.timeout(SAVE_SET_TIMEOUT_SECONDS):
                await save_beatmapset(beatmapset_id, looked_up_id=looked_up_id)
        except OsuApiBackoffError:
            pass
        except Exception:
            logging.warning(
                "Failed to save a beatmapset (using our copy for now)",
                extra={"beatmapset_id": beatmapset_id},
                exc_info=True,
            )
        finally:
            saving_beatmapset_ids.discard(beatmapset_id)

    saving_beatmapset_ids.add(beatmapset_id)
    job_scheduling.schedule_job(save())


async def _refresh_if_due(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap | None:
    """Asking osu! takes long, so whoever asked for the beatmap gets our copy meanwhile."""
    if beatmap.latest_update == 0:
        # The admin panel took its status away, and wants osu!'s instead.
        return await _refresh(beatmap)

    if beatmap.deserves_update:
        save_beatmapset_in_background(
            beatmap.beatmapset_id,
            looked_up_id=beatmap.beatmap_id,
        )
    return beatmap


async def _save_new(osu_api_beatmap: osu_api_v1.Beatmap) -> AkatsukiBeatmap | None:
    """Whoever asked for the beatmap doesn't wait for the others of its set.

    None if osu! has another beatmap with the same md5, and we already have that one.
    """
    other = await _fetch_other_with_same_md5(osu_api_beatmap)
    if other is not None:
        # If it was deleted and uploaded again, only the new one is still there.
        other = await _update_from_osu_api(other)
        if other is not None and other.beatmap_md5 == osu_api_beatmap.file_md5:
            return None

    beatmap = await _save_from_osu_api(osu_api_beatmap)
    save_beatmapset_in_background(beatmap.beatmapset_id)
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

        return await _save_new(osu_api_v1_beatmap)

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

        return await _save_new(osu_api_v1_beatmap)

    return await _refresh_if_due(beatmap)


async def fetch_complete_beatmap(beatmap_id: int) -> AkatsukiBeatmap | None:
    """Our copy of a beatmap, or None if we don't have everything that osu! says about it."""
    beatmap = await akatsuki_beatmaps.fetch_one_by_id(beatmap_id)
    if beatmap is None or beatmap.osu_data is None:
        return None

    if beatmap.deserves_update:
        save_beatmapset_in_background(beatmap.beatmapset_id)
    return beatmap


async def fetch_complete_beatmapset(beatmapset_id: int) -> list[AkatsukiBeatmap]:
    """Our copies of all beatmaps of a set, or none if we don't have all of them."""
    beatmaps = await akatsuki_beatmaps.fetch_all_by_set(beatmapset_id)
    if not all(beatmap.is_set_complete for beatmap in beatmaps):
        return []

    if any(beatmap.deserves_update for beatmap in beatmaps):
        save_beatmapset_in_background(beatmapset_id)
    return beatmaps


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
