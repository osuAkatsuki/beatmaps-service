import logging
from typing import Literal

import fosu

from app.adapters.osu_api_v1 import Beatmap
from app.common_models import GameMode
from app.usecases import osu_files

MANIA_HOLD_TICK_MS = 100

# Akatsuki is played on stable, which gives some sliders another number of ticks than lazer.
CLIENT: Literal["stable"] = "stable"


class UnknownMaxComboError(Exception): ...


async def fetch_max_combo(osu_api_beatmap: Beatmap) -> int:
    """The max combo osu! gives, or if it has none, the one calculated from the .osu file.

    It can really be 0: neither spinners nor drum rolls add combo in osu!taiko, for example.

    Raises UnknownMaxComboError if it can't be calculated either.
    """
    if osu_api_beatmap.max_combo:
        return osu_api_beatmap.max_combo

    if osu_api_beatmap.mode is GameMode.TAIKO:
        return osu_api_beatmap.count_normal

    object_count = (
        osu_api_beatmap.count_normal
        + osu_api_beatmap.count_slider
        + osu_api_beatmap.count_spinner
    )
    if object_count == 0:
        return 0

    osu_file_data = await osu_files.fetch_version(
        beatmap_id=osu_api_beatmap.beatmap_id,
        beatmap_md5=osu_api_beatmap.file_md5,
    )
    if osu_file_data is None:
        raise _unknown(osu_api_beatmap, "nobody has its .osu file")

    try:
        if osu_api_beatmap.mode is GameMode.MANIA:
            return _calculate_in_mania(osu_file_data)
        return _calculate_with_sliders(osu_file_data, osu_api_beatmap.mode)
    except ValueError as error:
        raise _unknown(osu_api_beatmap, "its .osu file can't be read") from error


def _calculate_in_mania(osu_file_data: bytes) -> int:
    beatmap = fosu.parse(
        osu_file_data,
        sections=fosu.Sections.HIT_OBJECTS,
        client=CLIENT,
    )
    max_combo = len(beatmap.hit_objects)
    for hit_object in beatmap.hit_objects:
        if isinstance(hit_object, fosu.HoldNote):
            duration = hit_object.end_time - hit_object.time
            max_combo += int(duration / MANIA_HOLD_TICK_MS)
    return max_combo


def _calculate_with_sliders(osu_file_data: bytes, mode: GameMode) -> int:
    beatmap = fosu.parse(
        osu_file_data,
        sections=(
            fosu.Sections.DIFFICULTY
            | fosu.Sections.TIMING_POINTS
            | fosu.Sections.HIT_OBJECTS
        ),
        calculate_slider_events=True,
        client=CLIENT,
    )
    max_combo = 0
    for hit_object in beatmap.hit_objects:
        if isinstance(hit_object, fosu.Slider):
            # A slider's end gives its combo at the legacy last tick, which a
            # slider without a path doesn't have.
            max_combo += sum(
                event.type is not fosu.SliderEventType.TAIL
                for event in hit_object.events
            )
        elif isinstance(hit_object, fosu.Spinner):
            # The bananas of an osu!catch spinner don't add combo.
            max_combo += mode is GameMode.OSU
        else:
            max_combo += 1
    return max_combo


def _unknown(osu_api_beatmap: Beatmap, reason: str) -> UnknownMaxComboError:
    logging.error(
        "Can't save a beatmap without its max combo",
        extra={"beatmap_id": osu_api_beatmap.beatmap_id, "reason": reason},
    )
    return UnknownMaxComboError(
        f"The max combo of beatmap {osu_api_beatmap.beatmap_id} is unknown: {reason}",
    )
