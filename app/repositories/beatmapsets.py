from datetime import datetime

from pydantic import BaseModel

from app import state


class Beatmapset(BaseModel):
    """What osu! says about a beatmapset. All of its beatmaps are saved with theirs."""

    beatmapset_id: int
    artist: str
    title: str
    artist_unicode: str | None
    """None if osu! doesn't have it, like the title's."""
    title_unicode: str | None
    creator_id: int
    creator_name: str
    source: str
    tags: str
    genre_id: int
    language_id: int
    has_video: bool
    has_storyboard: bool
    favourite_count: int
    osu_status: int
    """osu!'s number for it, not a RankedStatus."""
    submitted_at: datetime
    """In UTC, like the other times."""
    updated_at: datetime
    ranked_at: datetime | None


COLUMNS = list(Beatmapset.model_fields)


async def fetch_one(beatmapset_id: int, /) -> Beatmapset | None:
    rec = await state.database.fetch_one(
        "SELECT * FROM beatmapsets WHERE beatmapset_id = :beatmapset_id",
        {"beatmapset_id": beatmapset_id},
    )
    return None if rec is None else Beatmapset.model_validate(dict(rec))


async def save(beatmapset: Beatmapset) -> None:
    query = f"""\
        INSERT INTO beatmapsets ({", ".join(COLUMNS)})
        VALUES ({", ".join(f":{column}" for column in COLUMNS)}) AS new
        ON DUPLICATE KEY UPDATE {", ".join(f"{column} = new.{column}" for column in COLUMNS)}
    """
    await state.database.execute(query, beatmapset.model_dump())


async def delete(beatmapset_id: int, /) -> None:
    await state.database.execute(
        "DELETE FROM beatmapsets WHERE beatmapset_id = :beatmapset_id",
        {"beatmapset_id": beatmapset_id},
    )
