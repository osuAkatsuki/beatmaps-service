import logging
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app.adapters import osu_mirrors
from app.adapters.osu_api_backoff import OsuApiBackoffError
from app.adapters.osu_api_v2 import api as osu_api_v2
from app.adapters.osu_api_v2.models import BeatmapExtended
from app.adapters.osu_api_v2.models import BeatmapsetExtended
from app.adapters.osu_api_v2.models import Category
from app.adapters.osu_mirrors.backends import nekoha
from app.common_models import CheesegullBeatmap
from app.common_models import CheesegullBeatmapset
from app.common_models import CheesegullRankedStatus
from app.common_models import GameMode
from app.common_models import RankedStatus
from app.expiring_lru_cache import ExpiringLruCache
from app.repositories.akatsuki_beatmaps import AkatsukiBeatmap
from app.repositories.beatmapsets import Beatmapset
from app.usecases import akatsuki_beatmaps

# Each cache holds at most this many beatmaps; a cached beatmapset counts as many
# as it has difficulties. Measured full, both caches together take 63-95 MB,
# however many difficulties the cached sets have.
MAX_CACHED_BEATMAPS = 20_000
NOT_FOUND_CACHE_TTL = timedelta(minutes=5)

# osu!'s status of beatmaps that hardly ever change any more, so that Nekoha's copy is as
# good as asking osu!, which allows us far fewer requests.
SETTLED_OSU_API_STATUSES = {"graveyard", "ranked", "approved", "loved"}

# Only for beatmaps that we haven't saved yet.
# What the osu! API says by ID, asked directly or copied by Nekoha. None means the osu! API
# answered "not found".
cheesegull_beatmaps_cache: ExpiringLruCache[int, CheesegullBeatmap | None] = (
    ExpiringLruCache(name="cheesegull_beatmaps", max_size=MAX_CACHED_BEATMAPS)
)
cheesegull_beatmapsets_cache: ExpiringLruCache[int, CheesegullBeatmapset | None] = (
    ExpiringLruCache(name="cheesegull_beatmapsets", max_size=MAX_CACHED_BEATMAPS)
)


def cheesegull_beatmap_from_osu_api_beatmap(
    beatmap: BeatmapExtended,
) -> "CheesegullBeatmap":
    return CheesegullBeatmap(
        BeatmapID=beatmap.id,
        ParentSetID=beatmap.beatmapset_id,
        DiffName=beatmap.version,
        FileMD5=beatmap.checksum or "",
        Mode=beatmap.mode_int,
        BPM=beatmap.bpm or 0,
        AR=beatmap.ar,
        OD=beatmap.accuracy,
        CS=beatmap.cs,
        HP=beatmap.drain,
        TotalLength=beatmap.total_length,
        HitLength=beatmap.hit_length,
        Playcount=beatmap.playcount,
        Passcount=beatmap.passcount,
        MaxCombo=beatmap.max_combo or 0,
        DifficultyRating=beatmap.difficulty_rating,
    )


def cheesegull_beatmapset_from_osu_api_beatmapset(
    osu_api_beatmapset: BeatmapsetExtended,
) -> "CheesegullBeatmapset":
    children_beatmaps: list[CheesegullBeatmap] = []
    for osu_api_beatmap in osu_api_beatmapset.beatmaps or []:
        if not isinstance(osu_api_beatmap, BeatmapExtended):
            raise ValueError("beatmapset.beatmaps is not a list of BeatmapExtended")
        cheesegull_beatmap = cheesegull_beatmap_from_osu_api_beatmap(osu_api_beatmap)
        children_beatmaps.append(cheesegull_beatmap)

    return CheesegullBeatmapset(
        SetID=osu_api_beatmapset.id,
        ChildrenBeatmaps=children_beatmaps,
        RankedStatus=osu_api_beatmapset.ranked,
        ApprovedDate=osu_api_beatmapset.ranked_date or datetime.min,
        LastUpdate=(osu_api_beatmapset.ranked_date or osu_api_beatmapset.last_updated),
        LastChecked=datetime.now(),  # TODO: Implement this
        Artist=osu_api_beatmapset.artist,
        Title=osu_api_beatmapset.title,
        Creator=osu_api_beatmapset.creator,
        Source=osu_api_beatmapset.source,
        Tags=osu_api_beatmapset.tags,
        HasVideo=osu_api_beatmapset.video,
        Genre=osu_api_beatmapset.genre.id if osu_api_beatmapset.genre else None,
        Language=(
            osu_api_beatmapset.language.id if osu_api_beatmapset.language else None
        ),
        Favourites=osu_api_beatmapset.favourite_count,
    )


def cheesegull_beatmap_from_ours(beatmap: AkatsukiBeatmap) -> CheesegullBeatmap:
    assert (
        beatmap.difficulty_name is not None
        and beatmap.exact_bpm is not None
        and beatmap.cs is not None
        and beatmap.hp is not None
        and beatmap.osu_play_count is not None
        and beatmap.osu_pass_count is not None
        and beatmap.stars is not None
    )
    return CheesegullBeatmap(
        BeatmapID=beatmap.beatmap_id,
        ParentSetID=beatmap.beatmapset_id,
        DiffName=beatmap.difficulty_name,
        FileMD5=beatmap.beatmap_md5,
        Mode=beatmap.mode,
        BPM=beatmap.exact_bpm,
        AR=beatmap.ar,
        OD=beatmap.od,
        CS=beatmap.cs,
        HP=beatmap.hp,
        TotalLength=beatmap.total_length,
        HitLength=beatmap.hit_length,
        Playcount=beatmap.osu_play_count,
        Passcount=beatmap.osu_pass_count,
        MaxCombo=beatmap.max_combo,
        DifficultyRating=beatmap.stars,
    )


def cheesegull_beatmapset_from_ours(
    beatmapset: Beatmapset,
    beatmaps: list[AkatsukiBeatmap],
) -> CheesegullBeatmapset:
    ranked_at = beatmapset.ranked_at and beatmapset.ranked_at.replace(tzinfo=UTC)
    updated_at = beatmapset.updated_at.replace(tzinfo=UTC)
    return CheesegullBeatmapset(
        SetID=beatmapset.beatmapset_id,
        ChildrenBeatmaps=[
            cheesegull_beatmap_from_ours(beatmap) for beatmap in beatmaps
        ],
        RankedStatus=beatmapset.osu_status,
        ApprovedDate=ranked_at or datetime.min,
        LastUpdate=ranked_at or updated_at,
        LastChecked=datetime.fromtimestamp(
            min(beatmap.latest_update for beatmap in beatmaps),
            tz=UTC,
        ),
        Artist=beatmapset.artist,
        Title=beatmapset.title,
        Creator=beatmapset.creator_name,
        Source=beatmapset.source,
        Tags=beatmapset.tags,
        HasVideo=beatmapset.has_video,
        Genre=beatmapset.genre_id,
        Language=beatmapset.language_id,
        Favourites=beatmapset.favourite_count,
    )


def get_osu_api_v2_search_ranked_status(
    cheesegull_status: CheesegullRankedStatus,
) -> Category | None:
    ranked_status = RankedStatus.from_osu_api(cheesegull_status)
    search_ranked_status = Category.from_ranked_status(ranked_status)
    return search_ranked_status


def _cache_ttl(osu_api_ranked_status: int) -> timedelta:
    return RankedStatus.from_osu_api(osu_api_ranked_status).refresh_interval()


def _beatmapset_cache_ttl(osu_api_beatmapset: BeatmapsetExtended) -> timedelta:
    """The shortest TTL of the set's status and its beatmaps' statuses, which can
    differ (e.g. difficulties left out of a loved set), since the set's entry and
    its beatmaps' entries expire together."""
    osu_api_ranked_statuses = [osu_api_beatmapset.ranked] + [
        osu_api_beatmap.ranked for osu_api_beatmap in osu_api_beatmapset.beatmaps or []
    ]
    return min(_cache_ttl(status) for status in osu_api_ranked_statuses)


def _cache_beatmapset_and_its_beatmaps(
    beatmapset_id: int,
    cheesegull_beatmapset: CheesegullBeatmapset,
    *,
    ttl: timedelta,
) -> None:
    cheesegull_beatmapsets_cache.set(
        beatmapset_id,
        cheesegull_beatmapset,
        ttl=ttl,
        size=max(1, len(cheesegull_beatmapset.ChildrenBeatmaps)),
    )
    _cache_beatmaps_of(cheesegull_beatmapset, ttl=ttl)


def _cache_beatmaps_of(
    cheesegull_beatmapset: CheesegullBeatmapset,
    *,
    ttl: timedelta,
) -> None:
    for cheesegull_beatmap in cheesegull_beatmapset.ChildrenBeatmaps:
        cheesegull_beatmaps_cache.set(
            cheesegull_beatmap.BeatmapID,
            cheesegull_beatmap,
            ttl=ttl,
        )


def _is_settled(osu_api_beatmap: BeatmapExtended) -> bool:
    return osu_api_beatmap.status in SETTLED_OSU_API_STATUSES


def _is_set_settled(osu_api_beatmapset: BeatmapsetExtended) -> bool:
    return osu_api_beatmapset.status in SETTLED_OSU_API_STATUSES and all(
        _is_settled(osu_api_beatmap)
        for osu_api_beatmap in osu_api_beatmapset.beatmaps or []
    )


async def fetch_one_cheesegull_beatmap(
    beatmap_id: int,
    *,
    client_ip_address: str | None,
    client_user_agent: str | None,
) -> CheesegullBeatmap | None:
    our_beatmap = await akatsuki_beatmaps.fetch_complete_beatmap(beatmap_id)
    if our_beatmap is not None:
        return cheesegull_beatmap_from_ours(our_beatmap)

    cached = cheesegull_beatmaps_cache.get(beatmap_id)
    if cached is not None:
        return cached.value

    osu_api_beatmap: BeatmapExtended | None
    cheesegull_beatmap: CheesegullBeatmap | None
    try:
        nekoha_beatmap = await nekoha.fetch_beatmap(beatmap_id)
        try:
            if nekoha_beatmap is not None and _is_settled(nekoha_beatmap):
                osu_api_beatmap = nekoha_beatmap
            else:
                osu_api_beatmap = await osu_api_v2.get_beatmap(beatmap_id)
            if osu_api_beatmap is None:
                cheesegull_beatmaps_cache.set(
                    beatmap_id,
                    None,
                    ttl=NOT_FOUND_CACHE_TTL,
                )
                return None

            cheesegull_beatmap = cheesegull_beatmap_from_osu_api_beatmap(
                osu_api_beatmap,
            )
        except Exception as exc:
            if nekoha_beatmap is not None:
                cheesegull_beatmap = cheesegull_beatmap_from_osu_api_beatmap(
                    nekoha_beatmap,
                )
            elif isinstance(exc, OsuApiBackoffError):
                return None
            else:
                # Fallback to mirror
                cheesegull_beatmap = await osu_mirrors.fetch_one_cheesegull_beatmap(
                    beatmap_id,
                )
                if cheesegull_beatmap is None:
                    return None
        else:
            cheesegull_beatmaps_cache.set(
                beatmap_id,
                cheesegull_beatmap,
                ttl=_cache_ttl(osu_api_beatmap.ranked),
            )
            # Not when it's cached, so that a set that can't be saved isn't tried each time
            akatsuki_beatmaps.save_beatmapset_in_background(
                osu_api_beatmap.beatmapset_id,
            )

        logging.debug(
            "Serving cheesegull beatmap",
            extra={
                "beatmap_id": beatmap_id,
                "client_ip_address": client_ip_address,
                "client_user_agent": client_user_agent,
            },
        )
        return cheesegull_beatmap
    except Exception:
        logging.exception(
            "Failed to fetch cheesegull beatmap",
            extra={
                "beatmap_id": beatmap_id,
                "client_ip_address": client_ip_address,
                "client_user_agent": client_user_agent,
            },
        )
        return None


async def fetch_one_cheesegull_beatmapset(
    beatmapset_id: int,
    *,
    client_ip_address: str | None,
    client_user_agent: str | None,
) -> CheesegullBeatmapset | None:
    our_beatmapset = await akatsuki_beatmaps.fetch_complete_beatmapset(beatmapset_id)
    if our_beatmapset is not None:
        return cheesegull_beatmapset_from_ours(*our_beatmapset)

    cached = cheesegull_beatmapsets_cache.get(beatmapset_id)
    if cached is not None:
        if cached.value is not None:
            # Keeps the set's beatmaps cached for as long as the set is looked up,
            # so /b/ lookups of any of them hit.
            _cache_beatmaps_of(cached.value, ttl=cached.time_left())
        return cached.value

    osu_api_beatmapset: BeatmapsetExtended | None
    cheesegull_beatmapset: CheesegullBeatmapset | None
    try:
        nekoha_beatmapset = await nekoha.fetch_beatmapset(beatmapset_id)
        try:
            if nekoha_beatmapset is not None and _is_set_settled(nekoha_beatmapset):
                osu_api_beatmapset = nekoha_beatmapset
            else:
                osu_api_beatmapset = await osu_api_v2.get_beatmapset(beatmapset_id)
            if osu_api_beatmapset is None:
                cheesegull_beatmapsets_cache.set(
                    beatmapset_id,
                    None,
                    ttl=NOT_FOUND_CACHE_TTL,
                )
                return None
            cheesegull_beatmapset = cheesegull_beatmapset_from_osu_api_beatmapset(
                osu_api_beatmapset,
            )
        except Exception as exc:
            if nekoha_beatmapset is not None:
                cheesegull_beatmapset = cheesegull_beatmapset_from_osu_api_beatmapset(
                    nekoha_beatmapset,
                )
            elif isinstance(exc, OsuApiBackoffError):
                return None
            else:
                # Fallback to mirror
                cheesegull_beatmapset = (
                    await osu_mirrors.fetch_one_cheesegull_beatmapset(
                        beatmapset_id,
                    )
                )
                if cheesegull_beatmapset is None:
                    return None
        else:
            _cache_beatmapset_and_its_beatmaps(
                beatmapset_id,
                cheesegull_beatmapset,
                ttl=_beatmapset_cache_ttl(osu_api_beatmapset),
            )
            # Not when it's cached, so that a set that can't be saved isn't tried each time
            akatsuki_beatmaps.save_beatmapset_in_background(beatmapset_id)

        logging.debug(
            "Serving cheesegull beatmapset",
            extra={
                "beatmapset_id": beatmapset_id,
                "client_ip_address": client_ip_address,
                "client_user_agent": client_user_agent,
            },
        )
        return cheesegull_beatmapset
    except Exception:
        logging.exception(
            "Failed to fetch cheesegull beatmapset",
            extra={
                "beatmapset_id": beatmapset_id,
                "client_ip_address": client_ip_address,
                "client_user_agent": client_user_agent,
            },
        )
        return None


async def cheesegull_search(
    query: str,
    status: CheesegullRankedStatus | None,
    mode: GameMode | None,
    offset: int,
    amount: int,
    client_ip_address: str | None,
    client_user_agent: str | None,
) -> list[CheesegullBeatmapset] | None:
    try:
        if status is not None:
            ranked_status = get_osu_api_v2_search_ranked_status(status)
            if ranked_status is None:
                logging.warning(
                    "Invalid cheesegull search status",
                    extra={
                        "search_status": status,
                        "client_ip_address": client_ip_address,
                        "client_user_agent": client_user_agent,
                    },
                )
                return None
        else:
            ranked_status = None

        num_fetched = 0
        cheesegull_beatmapsets: list[CheesegullBeatmapset] = []
        page = offset // amount + 1
        while num_fetched < amount:
            osu_api_search_response = await osu_api_v2.search_beatmapsets(
                query=query,
                mode=mode,
                category=ranked_status,
                page=page,
            )
            if not osu_api_search_response.beatmapsets:
                break
            cheesegull_beatmapsets.extend(
                [
                    cheesegull_beatmapset_from_osu_api_beatmapset(osu_api_beatmapset)
                    for osu_api_beatmapset in osu_api_search_response.beatmapsets
                ],
            )
            page += 1
            num_fetched += len(osu_api_search_response.beatmapsets)

        logging.debug(
            "Serving cheesegull search",
            extra={
                "query": query,
                "page": page,
                "results_count": len(cheesegull_beatmapsets),
                "client_ip_address": client_ip_address,
                "client_user_agent": client_user_agent,
            },
        )
        return cheesegull_beatmapsets
    except OsuApiBackoffError:
        return None
    except Exception:
        logging.exception(
            "Failed to fetch cheesegull search",
            extra={
                "query": query,
                "client_ip_address": client_ip_address,
                "client_user_agent": client_user_agent,
            },
        )
        return None
