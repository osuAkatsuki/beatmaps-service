from datetime import datetime
from enum import Enum

from databases.interfaces import Record
from pydantic import BaseModel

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
    difficulty_name: str | None
    """This and everything below is exactly what osu! says, or None if it isn't saved yet."""
    cs: float | None
    hp: float | None
    stars: float | None
    exact_bpm: float | None
    osu_play_count: int | None
    osu_pass_count: int | None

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
        difficulty_name=rec["difficulty_name"],
        cs=rec["cs"],
        hp=rec["hp"],
        stars=rec["stars"],
        exact_bpm=rec["exact_bpm"],
        osu_play_count=rec["osu_play_count"],
        osu_pass_count=rec["osu_pass_count"],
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
        "difficulty_name": beatmap.difficulty_name,
        "cs": beatmap.cs,
        "hp": beatmap.hp,
        "stars": beatmap.stars,
        "exact_bpm": beatmap.exact_bpm,
        "osu_play_count": beatmap.osu_play_count,
        "osu_pass_count": beatmap.osu_pass_count,
    }


async def create_or_replace(beatmap: AkatsukiBeatmap) -> AkatsukiBeatmap:
    query = """\
        REPLACE INTO beatmaps (
            beatmap_id, beatmapset_id, beatmap_md5, song_name, file_name,
            ar, od, mode, max_combo, hit_length, total_length, bpm, ranked, latest_update,
            ranked_status_freezed, playcount, passcount, rating,
            bancho_ranked_status, count_circles, count_spinners, count_sliders,
            bancho_creator_id, bancho_creator_name, key_count,
            difficulty_name, cs, hp, stars, exact_bpm, osu_play_count, osu_pass_count
        )
        VALUES (
            :beatmap_id, :beatmapset_id, :beatmap_md5, :song_name, :file_name,
            :ar, :od, :mode, :max_combo, :hit_length, :total_length, :bpm, :ranked, :latest_update,
            :ranked_status_freezed, :playcount, :passcount, :rating,
            :bancho_ranked_status, :count_circles, :count_spinners, :count_sliders,
            :bancho_creator_id, :bancho_creator_name, :key_count,
            :difficulty_name, :cs, :hp, :stars, :exact_bpm, :osu_play_count, :osu_pass_count
        )
    """
    await state.database.execute(
        query=query,
        values=_column_values(beatmap),
    )
    rec = await state.database.fetch_one(
        """\
        SELECT * FROM beatmaps WHERE beatmap_id = :beatmap_id
        """,
        {"beatmap_id": beatmap.beatmap_id},
    )
    assert rec is not None

    return _parse_akatsuki_beatmap_record(rec)


async def update(beatmap: AkatsukiBeatmap) -> None:
    query = """\
        UPDATE beatmaps
        SET beatmapset_id = :beatmapset_id,
            beatmap_md5 = :beatmap_md5,
            song_name = :song_name,
            file_name = :file_name,
            ar = :ar,
            od = :od,
            mode = :mode,
            max_combo = :max_combo,
            hit_length = :hit_length,
            total_length = :total_length,
            bpm = :bpm,
            ranked = :ranked,
            latest_update = :latest_update,
            ranked_status_freezed = :ranked_status_freezed,
            playcount = :playcount,
            passcount = :passcount,
            rating = :rating,
            bancho_ranked_status = :bancho_ranked_status,
            count_circles = :count_circles,
            count_spinners = :count_spinners,
            count_sliders = :count_sliders,
            bancho_creator_id = :bancho_creator_id,
            bancho_creator_name = :bancho_creator_name,
            key_count = :key_count,
            difficulty_name = :difficulty_name,
            cs = :cs,
            hp = :hp,
            stars = :stars,
            exact_bpm = :exact_bpm,
            osu_play_count = :osu_play_count,
            osu_pass_count = :osu_pass_count
        WHERE beatmap_id = :beatmap_id
    """
    await state.database.execute(query=query, values=_column_values(beatmap))


async def delete_by_md5(beatmap_md5: str, /) -> None:
    await state.database.execute(
        "DELETE FROM beatmaps WHERE beatmap_md5 = :beatmap_md5",
        {"beatmap_md5": beatmap_md5},
    )
