import logging
from typing import Literal
from typing import NamedTuple

import fosu

from app.adapters.osu_api_v1 import Beatmap
from app.common_models import GameMode
from app.usecases import osu_files

MANIA_HOLD_TICK_MS = 100

# Akatsuki is played on stable. osu!'s own values follow lazer, which gives some sliders
# another number of ticks, and measures some beatmaps to the end of their last object.
CLIENT: Literal["stable"] = "stable"


class Measurements(NamedTuple):
    max_combo: int
    """It can really be 0: neither spinners nor drum rolls add combo in osu!taiko, for example."""
    hit_length: int
    total_length: int


class UnknownMaxComboError(Exception): ...


async def measure(osu_api_beatmap: Beatmap) -> Measurements:
    """Measures a beatmap as it's played on stable, from its .osu file.

    Without a file that can be read, these are the values osu! gives.

    Raises UnknownMaxComboError if osu! doesn't give a max combo either.
    """
    max_combo_from_osu = _max_combo_from_osu(osu_api_beatmap)
    osu_file_data = await osu_files.fetch_version(
        beatmap_id=osu_api_beatmap.beatmap_id,
        beatmap_md5=osu_api_beatmap.file_md5,
        # Our requests to osu! are limited, so they're only used if there's no other way.
        ask_osu=max_combo_from_osu is None,
    )
    if osu_file_data is not None:
        try:
            return _measure_osu_file(osu_file_data, osu_api_beatmap.mode)
        except ValueError:
            logging.warning(
                "Can't read a beatmap's .osu file",
                extra={"beatmap_id": osu_api_beatmap.beatmap_id},
            )

    if max_combo_from_osu is None:
        reason = (
            "nobody has its .osu file"
            if osu_file_data is None
            else "its .osu file can't be read"
        )
        logging.error(
            "Can't save a beatmap without its max combo",
            extra={"beatmap_id": osu_api_beatmap.beatmap_id, "reason": reason},
        )
        raise UnknownMaxComboError(
            f"The max combo of beatmap {osu_api_beatmap.beatmap_id} is unknown: {reason}",
        )

    return Measurements(
        max_combo=max_combo_from_osu,
        hit_length=osu_api_beatmap.hit_length,
        total_length=osu_api_beatmap.total_length,
    )


def _max_combo_from_osu(osu_api_beatmap: Beatmap) -> int | None:
    if osu_api_beatmap.max_combo:
        return osu_api_beatmap.max_combo

    if osu_api_beatmap.mode is GameMode.TAIKO:
        return osu_api_beatmap.count_normal

    object_count = (
        osu_api_beatmap.count_normal
        + osu_api_beatmap.count_slider
        + osu_api_beatmap.count_spinner
    )
    return 0 if object_count == 0 else None


def _measure_osu_file(osu_file_data: bytes, mode: GameMode) -> Measurements:
    has_slider_ticks = mode in {GameMode.OSU, GameMode.FRUITS}
    sections = fosu.Sections.EVENTS | fosu.Sections.HIT_OBJECTS
    if has_slider_ticks:
        sections |= fosu.Sections.DIFFICULTY | fosu.Sections.TIMING_POINTS

    beatmap = fosu.parse(
        osu_file_data,
        sections=sections,
        calculate_slider_events=has_slider_ticks,
        client=CLIENT,
    )
    if not beatmap.hit_objects:
        return Measurements(max_combo=0, hit_length=0, total_length=0)

    # Like osu!, lengths end where the last object starts.
    first_ms = beatmap.hit_objects[0].time
    last_ms = beatmap.hit_objects[-1].time
    breaks_ms = sum(pause.end - pause.start for pause in beatmap.breaks)
    total_length = max(0, round(last_ms / 1000))
    hit_length = max(0, round((last_ms - first_ms - breaks_ms) / 1000))
    return Measurements(
        max_combo=sum(_combo(obj, mode) for obj in beatmap.hit_objects),
        # Objects can start before the song does.
        hit_length=min(hit_length, total_length),
        total_length=total_length,
    )


def _combo(hit_object: fosu.HitObject, mode: GameMode) -> int:
    match hit_object:
        case fosu.Slider() if mode is GameMode.TAIKO:
            return 0
        case fosu.Slider():
            # A slider's end gives its combo at the legacy last tick, which a
            # slider without a path doesn't have.
            return sum(
                event.type is not fosu.SliderEventType.TAIL
                for event in hit_object.events
            )
        case fosu.Spinner():
            # The bananas of an osu!catch spinner don't add combo.
            return int(mode is GameMode.OSU)
        case fosu.HoldNote():
            duration_ms = hit_object.end_time - hit_object.time
            return 1 + int(duration_ms / MANIA_HOLD_TICK_MS)
        case _:
            return 1
