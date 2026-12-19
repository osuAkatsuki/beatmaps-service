import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app import settings
from app import state


async def get_object_data(key: str) -> bytes | None:
    try:
        s3_object = await state.s3_client.get_object(
            Bucket=settings.AWS_S3_BUCKET_NAME,
            Key=key,
        )
    except state.s3_client.exceptions.NoSuchKey:
        return None
    except Exception:
        logging.exception(
            "Unexpected error when fetching object data from S3",
            exc_info=True,
            extra={"object_key": key},
        )
        return None

    return await s3_object["Body"].read()


@dataclass
class S3Object:
    data: bytes
    last_modified: datetime


async def get_object(key: str, *, timeout_seconds: float) -> S3Object | None:
    """\
    Read an object and when it was last written.

    Returns None when the object is missing, or when the read fails or takes
    longer than `timeout_seconds`.
    """
    try:
        async with asyncio.timeout(timeout_seconds):
            s3_object = await state.s3_client.get_object(
                Bucket=settings.AWS_S3_BUCKET_NAME,
                Key=key,
            )
            async with s3_object["Body"] as body:
                data = await body.read()
    except state.s3_client.exceptions.NoSuchKey:
        return None
    except TimeoutError:
        logging.warning(
            "Reading object from S3 took too long",
            extra={"object_key": key, "timeout_seconds": timeout_seconds},
        )
        return None
    except Exception:
        logging.exception(
            "Unexpected error when fetching object from S3",
            exc_info=True,
            extra={"object_key": key},
        )
        return None

    return S3Object(data=data, last_modified=s3_object["LastModified"])


async def save_object_data(
    key: str,
    data: bytes,
    *,
    max_age: int | None = None,
) -> None:
    try:
        params: dict[str, Any] = {}
        if max_age is not None:
            params["CacheControl"] = f"max-age={max_age}"

        await state.s3_client.put_object(
            Bucket=settings.AWS_S3_BUCKET_NAME,
            Key=key,
            Body=data,
            **params,
        )
    except Exception:
        logging.exception(
            "Unexpected error when saving object data from S3",
            exc_info=True,
            extra={"object_key": key, "data_size": len(data)},
        )
        return None


async def delete_object(key: str) -> None:
    try:
        await state.s3_client.delete_object(
            Bucket=settings.AWS_S3_BUCKET_NAME,
            Key=key,
        )
    except Exception:
        logging.warning(
            "Failed to delete object from S3",
            exc_info=True,
            extra={"object_key": key},
        )
        return None
