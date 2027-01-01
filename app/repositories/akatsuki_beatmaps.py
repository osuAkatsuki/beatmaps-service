from datetime import datetime
from enum import Enum

from databases.interfaces import Record
from pydantic import BaseModel
from pydantic import Field

from app import state
from app.common_models import GameMode
from app.common_models import RankedStatus


class AkatsukiBeatmapSortBy(str, Enum):
    LATEST_UPDATE = "latest_update"
    PLAYCOUNT = "playcount"
    PASSCOUNT = "passcount"
    RATING = "rating"


class SortOrder(str, Enum):
    ASC = "asc"
    DESC = "desc"


class OsuData(BaseModel):
    """What only the page of a beatmap shows, exactly as osu! sends it. Each field is a column."""

    difficulty_name: str
    cs: float
    hp: float
    stars: float
    """Without mods, in the beatmap's own mode."""
    exact_bpm: float
    bancho_playcount: int
    bancho_passcount: int
    bancho_api_status: int
    """osu!'s number for it, not a RankedStatus."""

    # The rest is about the set, and the same for all of its beatmaps.
    artist: str
    title: str
    artist_unicode: str | None
    """None if osu! doesn't have it, like the title's."""
    title_unicode: str | None
    source: str
    tags: str
    genre_id: int
    language_id: int
    has_video: bool
    has_storyboard: bool
    bancho_favourite_count: int
    bancho_submitted_at: datetime
    """In UTC, like the other times."""
    bancho_updated_at: datetime
    bancho_ranked_at: datetime | None


OSU_DATA_COLUMNS = list(OsuData.model_fields)


class AkatsukiBeatmap(BaseModel):
    beatmap_id: int
    beatmapset_id: int
    beatmap_md5: str
    song_name: str
    file_name: str
    ar: float
    od: float
    mode: GameMode
    max_combo: int
    hit_length: int
    """Seconds from the first object to the last, without the breaks."""
    total_length: int
    """Seconds from the start of the song to the last object."""
    bpm: int
    ranked: RankedStatus
    latest_update: int
    ranked_status_freezed: bool
    playcount: int
    passcount: int
    rating: float
    bancho_ranked_status: RankedStatus
    """NOT_SUBMITTED if osu! no longer has it."""
    count_circles: int
    count_spinners: int
    count_sliders: int
    bancho_creator_id: int
    bancho_creator_name: str
    key_count: int | None
    """Only mania maps have one."""
    is_set_complete: bool
    """Whether all beatmaps that osu! has in this set are saved."""
    osu_data: OsuData | None = Field(exclude=True)
    """None if it isn't saved yet. Not part of our API's answers."""

    @property
    def deserves_update(self) -> bool:
        last_updated = datetime.fromtimestamp(self.latest_update)
        refresh_interval = self.bancho_ranked_status.refresh_interval()
        return last_updated <= (datetime.now() - refresh_interval)

    @property
    def url(self) -> str:
        return f"https://osu.ppy.sh/beatmaps/{self.beatmap_id}"

    @property
    def set_url(self) -> str:
        return f"https://osu.ppy.sh/beatmapsets/{self.beatmapset_id}"

    @property
    def embed(self) -> str:
        return f"[{self.url} {self.song_name}]"


def _parse_akatsuki_beatmap_record(rec: Record) -> AkatsukiBeatmap:
    return AkatsukiBeatmap(
        beatmap_id=rec["beatmap_id"],
        beatmapset_id=rec["beatmapset_id"],
        beatmap_md5=rec["beatmap_md5"],
        song_name=rec["song_name"],
        file_name=rec["file_name"],
        ar=rec["ar"],
        od=rec["od"],
        mode=rec["mode"],
        max_combo=rec["max_combo"],
        hit_length=rec["hit_length"],
        total_length=rec["total_length"],
        bpm=rec["bpm"],
        ranked=rec["ranked"],
        latest_update=rec["latest_update"],
        ranked_status_freezed=rec["ranked_status_freezed"],
        playcount=rec["playcount"],
        passcount=rec["passcount"],
        rating=rec["rating"],
        bancho_ranked_status=rec["bancho_ranked_status"],
        count_circles=rec["count_circles"],
        count_spinners=rec["count_spinners"],
        count_sliders=rec["count_sliders"],
        bancho_creator_id=rec["bancho_creator_id"],
        bancho_creator_name=rec["bancho_creator_name"],
        key_count=rec["key_count"],
        is_set_complete=rec["is_set_complete"],
        osu_data=(
            OsuData.model_validate({column: rec[column] for column in OSU_DATA_COLUMNS})
            if rec["difficulty_name"] is not None
            else None
        ),
    )


SORT_COLUMNS = {
    AkatsukiBeatmapSortBy.LATEST_UPDATE: "latest_update",
    AkatsukiBeatmapSortBy.PLAYCOUNT: "playcount",
    AkatsukiBeatmapSortBy.PASSCOUNT: "passcount",
    AkatsukiBeatmapSortBy.RATING: "rating",
}


SORT_ORDERS = {
    SortOrder.ASC: "ASC",
    SortOrder.DESC: "DESC",
}


def _add_int_values_filter(
    *,
    conditions: list[str],
    values: dict[str, object],
    column_name: str,
    param_name: str,
    filter_values: list[int],
) -> None:
    if not filter_values:
        return

    placeholders: list[str] = []
    for index, filter_value in enumerate(filter_values):
        placeholder_name = f"{param_name}_{index}"
        placeholders.append(f":{placeholder_name}")
        values[placeholder_name] = filter_value

    conditions.append(f"{column_name} IN ({', '.join(placeholders)})")


async def fetch_one_by_md5(beatmap_md5: str, /) -> AkatsukiBeatmap | None:
    query = """\
        SELECT * FROM beatmaps WHERE beatmap_md5 = :beatmap_md5
    """
    rec = await state.database.fetch_one(query, {"beatmap_md5": beatmap_md5})
    if rec is None:
        return None
    return _parse_akatsuki_beatmap_record(rec)


async def fetch_one_by_id(beatmap_id: int, /) -> AkatsukiBeatmap | None:
    query = """\
        SELECT * FROM beatmaps WHERE beatmap_id = :beatmap_id
    """
    rec = await state.database.fetch_one(query, {"beatmap_id": beatmap_id})
    if rec is None:
        return None
    return _parse_akatsuki_beatmap_record(rec)


async def fetch_all_by_set(beatmapset_id: int, /) -> list[AkatsukiBeatmap]:
    query = """\
        SELECT * FROM beatmaps WHERE beatmapset_id = :beatmapset_id ORDER BY beatmap_id
    """
    recs = await state.database.fetch_all(query, {"beatmapset_id": beatmapset_id})
    return [_parse_akatsuki_beatmap_record(rec) for rec in recs]


async def fetch_one_by_id_and_lock(beatmap_id: int, /) -> AkatsukiBeatmap | None:
    """Nobody else can change the beatmap until the current transaction ends."""
    query = """\
        SELECT * FROM beatmaps WHERE beatmap_id = :beatmap_id FOR UPDATE
    """
    rec = await state.database.fetch_one(query, {"beatmap_id": beatmap_id})
    if rec is None:
        return None
    return _parse_akatsuki_beatmap_record(rec)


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
    conditions: list[str] = []
    values: dict[str, object] = {"offset": offset, "limit": limit}

    if only_custom_ranked:
        conditions.append("ranked != bancho_ranked_status")

    if ranked is not None:
        _add_int_values_filter(
            conditions=conditions,
            values=values,
            column_name="ranked",
            param_name="ranked",
            filter_values=[ranked_status.value for ranked_status in ranked],
        )

    if mode is not None:
        _add_int_values_filter(
            conditions=conditions,
            values=values,
            column_name="mode",
            param_name="mode",
            filter_values=[game_mode.value for game_mode in mode],
        )

    if bancho_creator_id is not None:
        conditions.append("bancho_creator_id = :bancho_creator_id")
        values["bancho_creator_id"] = bancho_creator_id

    if bancho_creator_name is not None:
        conditions.append("bancho_creator_name = :bancho_creator_name")
        values["bancho_creator_name"] = bancho_creator_name

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sort_column = SORT_COLUMNS[sort_by]
    sort_direction = SORT_ORDERS[sort_order]
    query = f"""\
        SELECT * FROM beatmaps
        {where_clause}
        ORDER BY {sort_column} {sort_direction}, beatmap_id ASC
        LIMIT :limit OFFSET :offset
    """
    recs = await state.database.fetch_all(query, values)
    return [_parse_akatsuki_beatmap_record(rec) for rec in recs]


def _column_values(beatmap: AkatsukiBeatmap) -> dict[str, object]:
    """All columns but is_set_complete, which isn't about a single beatmap."""
    assert beatmap.osu_data is not None
    return {
        "beatmap_id": beatmap.beatmap_id,
        "beatmapset_id": beatmap.beatmapset_id,
        "beatmap_md5": beatmap.beatmap_md5,
        "song_name": beatmap.song_name,
        "file_name": beatmap.file_name,
        "ar": beatmap.ar,
        "od": beatmap.od,
        "mode": beatmap.mode.value,
        "max_combo": beatmap.max_combo,
        "hit_length": beatmap.hit_length,
        "total_length": beatmap.total_length,
        "bpm": beatmap.bpm,
        "ranked": beatmap.ranked.value,
        "latest_update": beatmap.latest_update,
        "ranked_status_freezed": beatmap.ranked_status_freezed,
        "playcount": beatmap.playcount,
        "passcount": beatmap.passcount,
        "rating": beatmap.rating,
        "bancho_ranked_status": beatmap.bancho_ranked_status.value,
        "count_circles": beatmap.count_circles,
        "count_spinners": beatmap.count_spinners,
        "count_sliders": beatmap.count_sliders,
        "bancho_creator_id": beatmap.bancho_creator_id,
        "bancho_creator_name": beatmap.bancho_creator_name,
        "key_count": beatmap.key_count,
        **beatmap.osu_data.model_dump(),
    }


async def create_or_replace(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap:
    values = _column_values(beatmap)
    query = f"""\
        REPLACE INTO beatmaps ({", ".join(values)})
        VALUES ({", ".join(f":{column}" for column in values)})
    """
    await state.database.execute(query=query, values=values)
    rec = await state.database.fetch_one(
        """\
        SELECT * FROM beatmaps WHERE beatmap_id = :beatmap_id
        """,
        {"beatmap_id": beatmap.beatmap_id},
    )
    assert rec is not None

    return _parse_akatsuki_beatmap_record(rec)


async def update(beatmap: AkatsukiBeatmap) -> None:
    values = _column_values(beatmap)
    query = f"""\
        UPDATE beatmaps
        SET {", ".join(f"{column} = :{column}" for column in values)}
        WHERE beatmap_id = :beatmap_id
    """
    await state.database.execute(query=query, values=values)


async def update_is_set_complete(beatmapset_id: int, *, is_complete: bool) -> None:
    query = """\
        UPDATE beatmaps
        SET is_set_complete = :is_complete
        WHERE beatmapset_id = :beatmapset_id AND is_set_complete != :is_complete
    """
    await state.database.execute(
        query,
        {"beatmapset_id": beatmapset_id, "is_complete": is_complete},
    )


async def update_latest_update(beatmap_id: int, *, latest_update: int) -> None:
    await state.database.execute(
        """\
        UPDATE beatmaps
        SET latest_update = :latest_update
        WHERE beatmap_id = :beatmap_id
        """,
        {"beatmap_id": beatmap_id, "latest_update": latest_update},
    )


async def delete_by_md5(beatmap_md5: str, /) -> None:
    await state.database.execute(
        "DELETE FROM beatmaps WHERE beatmap_md5 = :beatmap_md5",
        {"beatmap_md5": beatmap_md5},
    )
