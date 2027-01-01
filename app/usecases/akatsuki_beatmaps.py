import asyncio
import logging
import re

from app import job_scheduling
from app import state
from app.adapters import discord_webhooks
from app.adapters import osu_api_v1
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.common_models import GameMode
from app.common_models import RankedStatus
from app.repositories import akatsuki_beatmaps
from app.repositories import beatmapsets
from app.repositories import stored_osu_files
from app.repositories import unknown_beatmaps
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmapSortBy
from app.repositories.akatsuki_beatmaps import SortOrder
from app.repositories.beatmapsets import Beatmapset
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
        difficulty_name=osu_api_beatmap.version,
        cs=osu_api_beatmap.diff_size,
        hp=osu_api_beatmap.diff_drain,
        stars=osu_api_beatmap.difficultyrating,
        exact_bpm=osu_api_beatmap.bpm,
        osu_play_count=osu_api_beatmap.playcount,
        osu_pass_count=osu_api_beatmap.passcount,
    )
    return akatsuki_beatmap


def _parse_beatmapset(osu_api_beatmaps: list[osu_api_v1.Beatmap]) -> Beatmapset:
    """osu! sends what it says about the set with each of its beatmaps."""
    beatmap = osu_api_beatmaps[0]
    return Beatmapset(
        beatmapset_id=beatmap.beatmapset_id,
        artist=beatmap.artist,
        title=beatmap.title,
        artist_unicode=beatmap.artist_unicode,
        title_unicode=beatmap.title_unicode,
        creator_id=beatmap.creator_id,
        creator_name=beatmap.creator,
        source=beatmap.source,
        tags=beatmap.tags,
        genre_id=beatmap.genre_id,
        language_id=beatmap.language_id,
        has_video=bool(beatmap.video),
        has_storyboard=bool(beatmap.storyboard),
        favourite_count=beatmap.favourite_count,
        # Some beatmaps of a set can be loved while the others stay in the graveyard.
        osu_status=max(beatmap.approved for beatmap in osu_api_beatmaps),
        submitted_at=beatmap.submit_date,
        updated_at=max(beatmap.last_update for beatmap in osu_api_beatmaps),
        ranked_at=beatmap.approved_date,
    )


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


async def save_beatmapset(beatmapset_id: int) -> bool:
    """Saves what osu! says about a set and all of its beatmaps.

    Returns whether we have everything about all of them now.
    """
    osu_api_beatmaps = await osu_api_v1.fetch_beatmapset(beatmapset_id)
    osu_beatmap_ids = {beatmap.beatmap_id for beatmap in osu_api_beatmaps}
    our_beatmaps = await akatsuki_beatmaps.fetch_all_by_set(beatmapset_id)
    if not osu_beatmap_ids <= {beatmap.beatmap_id for beatmap in our_beatmaps}:
        # A saved set has all of its beatmaps, so it isn't one until they are saved.
        await beatmapsets.delete(beatmapset_id)

    are_saved = [await _save_one_of_set(beatmap) for beatmap in osu_api_beatmaps]
    for beatmap in our_beatmaps:
        is_ours_too = beatmap.playcount > 0 or beatmap.ranked_status_freezed
        if beatmap.beatmap_id not in osu_beatmap_ids and not is_ours_too:
            await _update_from_osu_api(beatmap)

    our_beatmaps = await akatsuki_beatmaps.fetch_all_by_set(beatmapset_id)
    if not osu_api_beatmaps:
        return not our_beatmaps
    if not all(are_saved) or any(b.difficulty_name is None for b in our_beatmaps):
        return False

    await beatmapsets.save(_parse_beatmapset(osu_api_beatmaps))
    return True


async def _save_one_of_set(osu_api_beatmap: osu_api_v1.Beatmap) -> bool:
    same_version = await akatsuki_beatmaps.fetch_one_by_md5(osu_api_beatmap.file_md5)
    if same_version and same_version.beatmap_id != osu_api_beatmap.beatmap_id:
        # We can only have one beatmap with an md5, and saving this one would delete it.
        logging.warning(
            "Another beatmap has the same md5",
            extra={
                "beatmap_id": osu_api_beatmap.beatmap_id,
                "other_beatmap_id": same_version.beatmap_id,
            },
        )
        return False
    try:
        await _save_from_osu_api(osu_api_beatmap)
    except UnknownMaxComboError:
        return False
    return True


def save_beatmapset_in_background(
    beatmapset_id: int,
    *,
    looked_up: AkatsukiBeatmap | None = None,
) -> None:
    """If too many sets are being saved, it's left to the next request for this one.

    The beatmap that a player looked up is deleted if osu! no longer has it.
    """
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
                await save_beatmapset(beatmapset_id)
                if looked_up is not None:
                    await _update_if_still_due(looked_up.beatmap_id)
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


async def _update_if_still_due(beatmap_id: int) -> None:
    beatmap = await akatsuki_beatmaps.fetch_one_by_id(beatmap_id)
    if beatmap is not None and beatmap.deserves_update:
        await _update_from_osu_api(beatmap)


async def _refresh_if_due(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap | None:
    """Asking osu! takes long, so whoever asked for the beatmap gets our copy meanwhile."""
    if beatmap.latest_update == 0:
        # The admin panel took its status away, and wants osu!'s instead.
        return await _refresh(beatmap)

    if beatmap.deserves_update:
        save_beatmapset_in_background(beatmap.beatmapset_id, looked_up=beatmap)
    return beatmap


async def _save_new(osu_api_beatmap: osu_api_v1.Beatmap) -> AkatsukiBeatmap:
    """Whoever asked for the beatmap doesn't wait for the others of its set."""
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
    if beatmap is None or beatmap.difficulty_name is None:
        return None

    if beatmap.deserves_update:
        save_beatmapset_in_background(beatmap.beatmapset_id)
    return beatmap


async def fetch_complete_beatmapset(
    beatmapset_id: int,
) -> tuple[Beatmapset, list[AkatsukiBeatmap]] | None:
    """Our copy of a set and its beatmaps, or None if we don't have all of them."""
    beatmapset = await beatmapsets.fetch_one(beatmapset_id)
    beatmaps = await akatsuki_beatmaps.fetch_all_by_set(beatmapset_id)
    if beatmapset is None or not beatmaps:
        return None

    if any(beatmap.deserves_update for beatmap in beatmaps):
        save_beatmapset_in_background(beatmapset_id)
    return beatmapset, beatmaps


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
