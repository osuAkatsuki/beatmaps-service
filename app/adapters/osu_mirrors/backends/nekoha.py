import logging

import httpx
from pydantic import ValidationError
from typing_extensions import override

from app.adapters.osu_api_v2.models import BeatmapExtended
from app.adapters.osu_api_v2.models import BeatmapsetExtended
from app.adapters.osu_mirrors.backends import AbstractBeatmapMirror
from app.adapters.osu_mirrors.backends import BeatmapMirrorResponse
from app.repositories.beatmap_mirror_requests import MirrorResource


class NekohaMirror(AbstractBeatmapMirror):
    name = "nekoha"
    base_url = "https://mirror.nekoha.moe"
    supported_resources = {MirrorResource.OSZ_FILE}

    @override
    async def fetch_beatmap_zip_data(
        self,
        beatmapset_id: int,
    ) -> BeatmapMirrorResponse[bytes | None]:
        response: httpx.Response | None = None
        try:
            response = await self.http_client.get(
                f"{self.base_url}/api/beatmapsets/{beatmapset_id}/download",
            )
            if response.status_code in (404, 451):
                return BeatmapMirrorResponse(
                    data=None,
                    is_success=True,
                    request_url=str(response.request.url),
                    status_code=response.status_code,
                )
            response.raise_for_status()
            return BeatmapMirrorResponse(
                data=response.read(),
                is_success=True,
                request_url=str(response.request.url),
                status_code=response.status_code,
            )
        except Exception as exc:
            return BeatmapMirrorResponse(
                data=None,
                is_success=False,
                request_url=str(response.request.url) if response else None,
                status_code=response.status_code if response else None,
                error_message=str(exc),
            )


# Whoever asks, such as a score submission, still has to wait for osu! after it.
lookup_http_client = httpx.AsyncClient(
    base_url=NekohaMirror.base_url,
    headers={"User-Agent": "Akatsuki-Beatmaps-Service/1.0"},
    timeout=httpx.Timeout(3.0),
)


async def fetch_osu_file_data(beatmap_id: int) -> bytes | None:
    """The file of a beatmap, in any version, or None if Nekoha has none or doesn't answer."""
    return await _look_up(f"/api/osu/{beatmap_id}")


async def fetch_beatmap(beatmap_id: int) -> BeatmapExtended | None:
    """Nekoha's copy of what the osu! API says about a beatmap, which can be weeks old.

    None if Nekoha has none or doesn't answer.
    """
    data = await _look_up(f"/api/beatmaps/{beatmap_id}")
    if data is None:
        return None
    try:
        return BeatmapExtended.model_validate_json(data)
    except ValidationError:
        logging.exception(
            "Failed to read a beatmap from Nekoha",
            extra={"beatmap_id": beatmap_id},
        )
        return None


async def fetch_beatmapset(beatmapset_id: int) -> BeatmapsetExtended | None:
    """Like fetch_beatmap, for a beatmapset with its beatmaps."""
    data = await _look_up(f"/api/beatmapsets/{beatmapset_id}")
    if data is None:
        return None
    try:
        return BeatmapsetExtended.model_validate_json(data)
    except ValidationError:
        logging.exception(
            "Failed to read a beatmapset from Nekoha",
            extra={"beatmapset_id": beatmapset_id},
        )
        return None


async def _look_up(path: str) -> bytes | None:
    try:
        response = await lookup_http_client.get(path)
        if response.status_code in (404, 451):
            return None
        response.raise_for_status()
        return response.content
    except httpx.HTTPError as exc:
        logging.warning(
            "Failed to look something up on Nekoha",
            extra={"path": path, "error": repr(exc)},
        )
        return None
