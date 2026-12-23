from databases import Database

from app.adapters.osu_api_v2.models import Tag
from app.adapters.osu_mirrors.tags import Votes


async def store_tags(database: Database, tags: list[Tag]) -> None:
    await database.execute_many(
        """\
        INSERT INTO osu_tags (id, name, description)
        VALUES (:id, :name, :description)
        ON DUPLICATE KEY UPDATE name = VALUES(name), description = VALUES(description)
        """,
        [
            {"id": tag.id, "name": tag.name, "description": tag.description}
            for tag in tags
        ],
    )


async def fetch_searchable_beatmaps(database: Database) -> dict[int, int]:
    """The beatmapsets of the ranked, approved and loved beatmaps, the most played ones first."""
    rows = await database.fetch_all(
        """\
        SELECT beatmap_id, beatmapset_id
        FROM beatmaps
        WHERE ranked IN (2, 3, 5)
        ORDER BY playcount DESC
        """,
    )
    return {row["beatmap_id"]: row["beatmapset_id"] for row in rows}


async def store_votes(database: Database, votes: dict[int, Votes]) -> int:
    """Makes the votes on these beatmaps the stored ones. Returns on how many they changed.

    The beatmaps should be close to each other by id, because it reads all between them.
    """
    async with database.transaction():
        stored: dict[int, Votes] = {}
        for row in await database.fetch_all(
            """\
            SELECT beatmap_id, tag_id, votes
            FROM beatmap_tags
            WHERE beatmap_id BETWEEN :first_beatmap_id AND :last_beatmap_id
            """,
            {"first_beatmap_id": min(votes), "last_beatmap_id": max(votes)},
        ):
            stored.setdefault(row["beatmap_id"], {})[row["tag_id"]] = row["votes"]
        changed = {
            beatmap_id: beatmap_votes
            for beatmap_id, beatmap_votes in votes.items()
            if beatmap_votes != stored.get(beatmap_id, {})
        }

        await database.execute_many(
            "DELETE FROM beatmap_tags WHERE beatmap_id = :beatmap_id",
            [{"beatmap_id": beatmap_id} for beatmap_id in changed],
        )
        await database.execute_many(
            """\
            INSERT INTO beatmap_tags (beatmap_id, tag_id, votes, strength)
            VALUES (:beatmap_id, :tag_id, :votes, :strength)
            """,
            [
                {
                    "beatmap_id": beatmap_id,
                    "tag_id": tag_id,
                    "votes": tag_votes,
                    "strength": strength(tag_votes, beatmap_votes),
                }
                for beatmap_id, beatmap_votes in changed.items()
                for tag_id, tag_votes in beatmap_votes.items()
            ],
        )
    return len(changed)


def strength(tag_votes: int, beatmap_votes: Votes) -> float:
    """How well a tag describes a beatmap: with many votes, and more than the other tags."""
    return round(tag_votes**2 / max(beatmap_votes.values()), 3)
