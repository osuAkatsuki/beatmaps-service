import asyncio
import hashlib
import io
import logging
import zipfile
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from enum import StrEnum

from app import job_scheduling
from app.adapters import aws_s3
from app.adapters import osu_mirrors
from app.repositories import akatsuki_beatmaps

# Sets are up to about 150 MB, so this allows reads as slow as 7.5 MB/s.
# Downloads come from the mirrors when a read takes longer.
S3_READ_TIMEOUT_SECONDS = 20.0

# Each save keeps its archive in memory and holds one of the S3 client's
# connections, which other reads share. So only a few run at once, each for a
# limited time, and a download that finds them all busy isn't copied.
MAX_CONCURRENT_COPY_SAVES = 2
COPY_SAVE_TIMEOUT_SECONDS = 120.0

# Our beatmaps table can lag behind osu!, or still hold a difficulty its mapper
# deleted, so even a fresh copy might never match it. Fetch a copy that doesn't
# match again only when it's at least this old.
OUTDATED_COPY_REFETCH_INTERVAL = timedelta(hours=24)

# Archives come from mirrors, so bound the work of reading their .osu files
MAX_OSU_FILES_PER_ARCHIVE = 500
MAX_OSU_FILES_TOTAL_SIZE = 128 * 1024 * 1024
OSU_FILE_READ_CHUNK_SIZE = 1024 * 1024

# zipfile only limits how much a read unpacks at once for these methods
OSU_FILE_COMPRESSION_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}

_beatmapset_ids_being_copied: set[int] = set()


class OszFileSource(StrEnum):
    S3_COPY = "s3_copy"
    MIRROR = "mirror"
    OUTDATED_S3_COPY_AS_MIRRORS_FAILED = "outdated_s3_copy_as_mirrors_failed"


def _osz_file_copy_key(beatmapset_id: int) -> str:
    # A lifecycle rule on the bucket deletes everything under "osz/" after
    # 90 days, so nothing else may be stored under that prefix.
    return f"osz/{beatmapset_id}.osz"


def _read_osu_file_md5s(osz_data: bytes) -> set[str] | None:
    """\
    Hash the .osu files in an .osz archive.

    Returns None unless the archive is complete, has at least one .osu file,
    and its .osu files are within the limits above.
    """
    md5s: set[str] = set()
    total_size = 0
    try:
        with zipfile.ZipFile(io.BytesIO(osz_data)) as archive:
            osu_files = [
                info
                for info in archive.infolist()
                if not info.is_dir() and info.filename.lower().endswith(".osu")
            ]
            if not osu_files or len(osu_files) > MAX_OSU_FILES_PER_ARCHIVE:
                return None
            if any(
                info.compress_type not in OSU_FILE_COMPRESSION_METHODS
                for info in osu_files
            ):
                return None

            for info in osu_files:
                md5 = hashlib.md5()
                with archive.open(info) as osu_file:
                    while chunk := osu_file.read(OSU_FILE_READ_CHUNK_SIZE):
                        total_size += len(chunk)
                        if total_size > MAX_OSU_FILES_TOTAL_SIZE:
                            return None
                        md5.update(chunk)
                md5s.add(md5.hexdigest())
    # zipfile raises many kinds of errors on a malformed archive
    except Exception:
        return None

    return md5s


async def _is_current(beatmapset_id: int, osz_data: bytes) -> bool:
    """Whether the archive has every difficulty our table has for the set."""
    expected_md5s = await akatsuki_beatmaps.fetch_md5s_by_beatmapset_id(
        beatmapset_id,
    )
    if not expected_md5s:
        return True

    archive_md5s = await asyncio.to_thread(_read_osu_file_md5s, osz_data)
    return archive_md5s is not None and expected_md5s <= archive_md5s


def _was_saved_recently(osz_file_copy: aws_s3.S3Object) -> bool:
    age = datetime.now(timezone.utc) - osz_file_copy.last_modified
    return age < OUTDATED_COPY_REFETCH_INTERVAL


def _start_saving_copy(beatmapset_id: int, osz_data: bytes) -> None:
    if (
        beatmapset_id in _beatmapset_ids_being_copied
        or len(_beatmapset_ids_being_copied) >= MAX_CONCURRENT_COPY_SAVES
    ):
        logging.info(
            "Not saving osz file copy, as enough copies are being saved",
            extra={"beatmapset_id": beatmapset_id},
        )
        return

    _beatmapset_ids_being_copied.add(beatmapset_id)
    job_scheduling.schedule_job(_save_copy(beatmapset_id, osz_data))


async def _save_copy(beatmapset_id: int, osz_data: bytes) -> None:
    try:
        if await asyncio.to_thread(_read_osu_file_md5s, osz_data) is None:
            logging.warning(
                "Not saving osz file copy, as it isn't a complete archive "
                "with .osu files within our limits",
                extra={"beatmapset_id": beatmapset_id, "data_size": len(osz_data)},
            )
            return

        async with asyncio.timeout(COPY_SAVE_TIMEOUT_SECONDS):
            await aws_s3.save_object_data(
                _osz_file_copy_key(beatmapset_id),
                osz_data,
            )
    except TimeoutError:
        logging.warning(
            "Saving osz file copy took too long",
            extra={"beatmapset_id": beatmapset_id, "data_size": len(osz_data)},
        )
    finally:
        _beatmapset_ids_being_copied.discard(beatmapset_id)


def _log_served(beatmapset_id: int, source: OszFileSource) -> None:
    logging.info(
        "Served osz file",
        extra={"beatmapset_id": beatmapset_id, "osz_file_source": source},
    )


async def fetch_beatmapset_osz_data(beatmapset_id: int) -> bytes | None:
    """\
    Fetch a beatmapset's .osz file from our copy, or else from the mirrors.

    A copy is used while it has every difficulty our table has for the set,
    and kept for a day even if it doesn't. A download from a mirror replaces
    the copy in the background, so saving it never delays or breaks the
    download.
    """
    osz_file_copy = await aws_s3.get_object(
        _osz_file_copy_key(beatmapset_id),
        timeout_seconds=S3_READ_TIMEOUT_SECONDS,
    )
    if osz_file_copy is not None and (
        _was_saved_recently(osz_file_copy)
        or await _is_current(beatmapset_id, osz_file_copy.data)
    ):
        _log_served(beatmapset_id, OszFileSource.S3_COPY)
        return osz_file_copy.data

    mirror_osz_data = await osu_mirrors.fetch_beatmap_zip_data(beatmapset_id)
    if mirror_osz_data is not None:
        _start_saving_copy(beatmapset_id, mirror_osz_data)
        _log_served(beatmapset_id, OszFileSource.MIRROR)
        return mirror_osz_data

    if osz_file_copy is not None:
        _log_served(beatmapset_id, OszFileSource.OUTDATED_S3_COPY_AS_MIRRORS_FAILED)
        return osz_file_copy.data

    return None
