import logging

import rosu_pp_py

from app.adapters.osu_api_v1 import Beatmap
from app.usecases import osu_files


class UnknownMaxComboError(Exception): ...


async def fetch_max_combo(osu_api_beatmap: Beatmap) -> int:
    """The max combo osu! gives, or if it has none, the one calculated from the .osu file.

    It can really be 0: neither spinners nor drum rolls add combo in osu!taiko, for example.

    Raises UnknownMaxComboError if it can't be calculated either.
    """
    if osu_api_beatmap.max_combo:
        return osu_api_beatmap.max_combo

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

    beatmap = rosu_pp_py.Beatmap(bytes=osu_file_data)
    if beatmap.is_suspicious():
        raise _unknown(osu_api_beatmap, "it's too extreme to calculate")
    return rosu_pp_py.Difficulty().calculate(beatmap).max_combo


def _unknown(osu_api_beatmap: Beatmap, reason: str) -> UnknownMaxComboError:
    logging.error(
        "Can't save a beatmap without its max combo",
        extra={"beatmap_id": osu_api_beatmap.beatmap_id, "reason": reason},
    )
    return UnknownMaxComboError(
        f"The max combo of beatmap {osu_api_beatmap.beatmap_id} is unknown: {reason}",
    )
