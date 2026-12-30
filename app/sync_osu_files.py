"""Copies the .osu file of every beatmap from the beatmaps bucket into a local folder, as
`<beatmap_id>.osu`.

Only the current version is kept: a file whose md5 is not the beatmap's is skipped.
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
from app.usecases.osu_files import old_osu_file_key
from app.usecases.osu_files import osu_file_key

# There are over a million beatmaps, so they're read in parts.
BEATMAPS_QUERY = """\
SELECT beatmap_id, beatmap_md5
FROM beatmaps
WHERE beatmap_id > :after_id
ORDER BY beatmap_id
LIMIT 10000
"""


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
    logging.info("Syncing .osu files", extra={"directory": str(out_dir)})

    counts: Counter[str] = Counter()
    pending: Iterator[tuple[int, str]] = iter(())
    async with database, aiobotocore.session.get_session().create_client(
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

            data = None
            for key in (osu_file_key(beatmap_id), old_osu_file_key(beatmap_id)):
                try:
                    response = await s3.get_object(
                        Bucket=settings.AWS_S3_BUCKET_NAME,
                        Key=key,
                    )
                    data = await response["Body"].read()
                except s3.exceptions.NoSuchKey:
                    continue
                if hash_content(data) == beatmap_md5:
                    break
            else:
                return "not_in_bucket" if data is None else "other_version"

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

        after_id = 0
        while rows := await database.fetch_all(BEATMAPS_QUERY, {"after_id": after_id}):
            pending = iter([(row["beatmap_id"], row["beatmap_md5"]) for row in rows])
            await asyncio.gather(*(worker() for _ in range(concurrency)))
            after_id = rows[-1]["beatmap_id"]
            logging.info(
                ".osu file sync progress",
                extra={"done_up_to_beatmap_id": after_id, **counts},
            )

    logging.info(".osu file sync finished", extra=dict(counts))
    return 0 if counts["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
