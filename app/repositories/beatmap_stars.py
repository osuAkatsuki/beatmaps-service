"""osu!'s star ratings without mods, each in the beatmap's own mode.

They share beatmap_pp with performance-service, which has a row for each combination of mods that
it calculates for ranked, approved and loved beatmaps. Its stars without mods are the same as osu!'s.
"""

from app import state


async def fetch_many(beatmap_ids: list[int], /) -> dict[int, float]:
    """By the beatmap's id, without those that we have none for."""
    if not beatmap_ids:
        return {}
    recs = await state.database.fetch_all(
        f"""\
        SELECT beatmap_id, stars
        FROM beatmap_pp
        WHERE beatmap_id IN ({",".join(map(str, beatmap_ids))})
        AND playstyle = 0 AND mods = 0 AND stars IS NOT NULL
        """,
    )
    return {rec["beatmap_id"]: rec["stars"] for rec in recs}


async def save(beatmap_id: int, *, beatmap_md5: str, stars: float) -> None:
    """Does nothing if another version of the beatmap is saved."""
    # Until performance-service counts what players farm, the usual mods are none.
    await state.database.execute(
        """\
        INSERT INTO beatmap_pp
            (beatmap_id, mode, playstyle, mods, pp, stars, best_plays, popularity, is_usual)
        SELECT beatmap_id, mode, 0, 0, NULL, :stars, 0, 0, 1
        FROM beatmaps
        WHERE beatmap_id = :beatmap_id AND beatmap_md5 = :beatmap_md5
        ON DUPLICATE KEY UPDATE mode = beatmaps.mode, stars = :stars
        """,
        {"beatmap_id": beatmap_id, "beatmap_md5": beatmap_md5, "stars": stars},
    )
