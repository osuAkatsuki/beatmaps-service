"""The .osu files that we keep, as `<beatmap_id>.osu` in one folder.

performance-service's processor reads them from the same folder.
"""

import asyncio
import logging
import uuid
from pathlib import Path

from app import settings


def _path(beatmap_id: int) -> Path:
    return settings.OSU_FILES_DIR / f"{beatmap_id}.osu"


async def fetch_one(beatmap_id: int, /) -> bytes | None:
    try:
        return await asyncio.to_thread(_path(beatmap_id).read_bytes)
    except FileNotFoundError:
        return None
    except OSError:
        logging.exception(
            "Failed to read a stored .osu file",
            extra={"beatmap_id": beatmap_id},
        )
        return None


async def save(beatmap_id: int, data: bytes) -> None:
    try:
        await asyncio.to_thread(_replace, _path(beatmap_id), data)
    except OSError:
        logging.exception(
            "Failed to store a .osu file",
            extra={"beatmap_id": beatmap_id, "data_size": len(data)},
        )


def _replace(path: Path, data: bytes) -> None:
    """Whoever reads the file meanwhile gets all of the old one or all of the new one."""
    temporary_path = path.with_name(f".{uuid.uuid4()}.tmp")
    try:
        temporary_path.write_bytes(data)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


async def delete(beatmap_id: int, /) -> None:
    try:
        await asyncio.to_thread(_path(beatmap_id).unlink, missing_ok=True)
    except OSError:
        logging.exception(
            "Failed to delete a stored .osu file",
            extra={"beatmap_id": beatmap_id},
        )
