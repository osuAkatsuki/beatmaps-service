import hashlib
import logging

from app.adapters import aws_s3
from app.adapters import osu_api_v1
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.adapters.osu_mirrors.backends import nekoha
from app.repositories import akatsuki_beatmaps


def hash_content(content: bytes) -> str:
    return hashlib.md5(content).hexdigest()


def osu_file_key(beatmap_id: int) -> str:
    """Where a beatmap's .osu file is stored in the bucket."""
    return f"/beatmaps/{beatmap_id}.osu"


def old_osu_file_key(beatmap_id: int) -> str:
    """Where files were stored until July 2024. Most are still only there.

    The leading slash makes it another folder. Nothing is saved to this one anymore.
    """
    return f"beatmaps/{beatmap_id}.osu"


def _is_valid_osu_file_data(beatmap_osu_file_data: bytes) -> bool:
    if not beatmap_osu_file_data:
        return False

    text = beatmap_osu_file_data[:8192].decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    if not lines or not lines[0].startswith("osu file format v"):
        return False

    return "[General]" in text and "[Metadata]" in text


async def fetch_version(
    *,
    beatmap_id: int,
    beatmap_md5: str,
    ask_osu: bool,
) -> bytes | None:
    """The file of exactly this version of a beatmap, or None if nobody has it.

    Without asking osu!, only our storage and Nekoha are looked at.

    Raises OsuApiBackoffError if osu! may have it, but can't be asked at the moment.
    """
    for key in (osu_file_key(beatmap_id), old_osu_file_key(beatmap_id)):
        data = await aws_s3.get_object_data(key)
        if data is not None and hash_content(data) == beatmap_md5:
            return data
    data = await nekoha.fetch_osu_file_data(beatmap_id)
    if data is not None and hash_content(data) == beatmap_md5:
        return data
    if not ask_osu:
        return None
    data = await osu_api_v1.fetch_beatmap_osu_file_data(beatmap_id)
    if data is not None and hash_content(data) == beatmap_md5:
        return data
    return None


async def fetch_beatmap_osu_file_data(
    beatmap_id: int,
    *,
    ask_osu: bool,
) -> bytes | None:
    """The beatmap's file, or None if there is none.

    Without asking osu!, only our storage and Nekoha are looked at. That's for work on
    many beatmaps at once, which would use up the requests that players need.

    Raises OsuApiBackoffError if osu! may have it, but can't be asked at the moment.
    """
    cached_data = await aws_s3.get_object_data(osu_file_key(beatmap_id))
    akatsuki_beatmap = await akatsuki_beatmaps.fetch_one_by_id(beatmap_id)
    beatmap_osu_file_data: bytes | None = None
    if akatsuki_beatmap is not None:
        beatmap_md5 = akatsuki_beatmap.beatmap_md5
        if cached_data is not None and hash_content(cached_data) == beatmap_md5:
            return cached_data

        old_data = await aws_s3.get_object_data(old_osu_file_key(beatmap_id))
        if old_data is not None and hash_content(old_data) == beatmap_md5:
            return old_data

        # Nekoha has no rate limit, and has files that osu! no longer has.
        nekoha_data = await nekoha.fetch_osu_file_data(beatmap_id)
        if nekoha_data is not None and hash_content(nekoha_data) == beatmap_md5:
            beatmap_osu_file_data = nekoha_data

    if beatmap_osu_file_data is None:
        if not ask_osu:
            return cached_data

        try:
            beatmap_osu_file_data = await osu_api_v1.fetch_beatmap_osu_file_data(
                beatmap_id,
            )
        except OsuApiBackoffError:
            if cached_data is None:
                raise
            logging.warning(
                "Serving stale beatmap s3 osu file cache during osu! API backoff",
                extra={"beatmap_id": beatmap_id},
            )
            return cached_data

    if beatmap_osu_file_data is None:
        return None

    if not _is_valid_osu_file_data(beatmap_osu_file_data):
        logging.warning(
            "Skipping invalid beatmap osu file cache save",
            extra={
                "beatmap_id": beatmap_id,
                "data_size": len(beatmap_osu_file_data),
            },
        )
        return None

    await aws_s3.save_object_data(
        osu_file_key(beatmap_id),
        beatmap_osu_file_data,
    )
    logging.info(
        "Saved beatmap osu file to s3",
        extra={"beatmap_id": beatmap_id},
    )
    # NOTE: this is a place where .osu files could become desynced
    #       with akatsuki beatmaps in the mysql database, however we've
    #       decided to not worry about this for now, as most use cases
    #       which rely on .osu files will also fetch the beatmap metadata,
    #       forcing an update to occur.

    return beatmap_osu_file_data
