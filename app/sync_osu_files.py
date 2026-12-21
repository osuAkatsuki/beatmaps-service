"""Copies the .osu file of every beatmap with passed scores from the beatmaps bucket into a local
folder, as `<beatmap_id>.osu`, for performance-service's recalculation to read.

Only the version the scores were set on is kept: a file whose md5 is not the beatmap's is skipped.
A file already in the folder with the beatmap's md5 is not downloaded again, so the sync can be run
again to resume or refresh. It reads only the bucket, never the osu! API.
"""

import asyncio
import logging
import os
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import aiobotocore.session
from aiobotocore.config import AioConfig
from databases import Database

from app import logger
from app import settings
from app.adapters import mysql
from app.usecases.osu_files import hash_content
from app.usecases.osu_files import osu_file_key

# Beatmaps with a passed score in any scores table, with the md5 of their current version
BEATMAPS_WITH_SCORES_QUERY = """\
SELECT b.beatmap_id, b.beatmap_md5
FROM beatmaps b
WHERE EXISTS (SELECT 1 FROM scores s WHERE s.beatmap_md5 = b.beatmap_md5 AND s.completed IN (2, 3))
OR EXISTS (SELECT 1 FROM scores_relax s WHERE s.beatmap_md5 = b.beatmap_md5 AND s.completed IN (2, 3))
OR EXISTS (SELECT 1 FROM scores_ap s WHERE s.beatmap_md5 = b.beatmap_md5 AND s.completed IN (2, 3))
"""

PROGRESS_LOG_INTERVAL = 10_000


async def main() -> int:
    logger.configure_logging()
    out_dir = Path(os.environ["OSU_FILES_DIR"])
    concurrency = int(os.environ.get("SYNC_CONCURRENCY", "32"))
    if concurrency < 1:
        raise ValueError(f"SYNC_CONCURRENCY must be at least 1, got {concurrency}")
    out_dir.mkdir(parents=True, exist_ok=True)

    database = Database(
        url=mysql.create_dsn(
            driver="aiomysql",
            username=settings.DB_USER,
            password=settings.DB_PASS,
            host=settings.DB_HOST,
            port=settings.DB_PORT,
            database=settings.DB_NAME,
        ),
    )
    await database.connect()
    try:
        rows = await database.fetch_all(BEATMAPS_WITH_SCORES_QUERY)
    finally:
        await database.disconnect()
    beatmaps = [(int(row["beatmap_id"]), str(row["beatmap_md5"])) for row in rows]
    logging.info(
        "Syncing .osu files",
        extra={"beatmaps": len(beatmaps), "directory": str(out_dir)},
    )

    counts: Counter[str] = Counter()
    pending: Iterator[tuple[int, str]] = iter(beatmaps)

    async with aiobotocore.session.get_session().create_client(
        service_name="s3",
        region_name=settings.AWS_S3_REGION_NAME,
        endpoint_url=settings.AWS_S3_ENDPOINT_URL,
        aws_access_key_id=settings.AWS_S3_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_S3_SECRET_ACCESS_KEY,
        config=AioConfig(max_pool_connections=concurrency),
    ) as s3:
        # The client is used directly rather than through app.adapters.aws_s3, which logs and
        # returns None on any error: the sync counts failures and exits non-zero on them.

        async def sync(beatmap_id: int, beatmap_md5: str) -> str:
            path = out_dir / f"{beatmap_id}.osu"
            if path.exists() and hash_content(path.read_bytes()) == beatmap_md5:
                return "already_synced"

            try:
                response = await s3.get_object(
                    Bucket=settings.AWS_S3_BUCKET_NAME,
                    Key=osu_file_key(beatmap_id),
                )
                data = await response["Body"].read()
            except s3.exceptions.NoSuchKey:
                return "not_in_bucket"

            if hash_content(data) != beatmap_md5:
                return "other_version"

            temporary_path = path.with_suffix(".osu.tmp")
            temporary_path.write_bytes(data)
            temporary_path.replace(path)
            return "downloaded"

        async def worker() -> None:
            for beatmap_id, beatmap_md5 in pending:
                try:
                    result = await sync(beatmap_id, beatmap_md5)
                except Exception:
                    logging.exception(
                        "Syncing a .osu file failed",
                        extra={"beatmap_id": beatmap_id},
                    )
                    result = "failed"

                counts[result] += 1
                done = sum(counts.values())
                if done % PROGRESS_LOG_INTERVAL == 0:
                    logging.info(
                        ".osu file sync progress",
                        extra={"done": done, "left": len(beatmaps) - done, **counts},
                    )

        await asyncio.gather(*(worker() for _ in range(concurrency)))

    logging.info(".osu file sync finished", extra=dict(counts))
    return 0 if counts["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
