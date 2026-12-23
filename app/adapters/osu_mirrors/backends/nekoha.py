import logging

import httpx
from typing_extensions import override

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


# Whoever asks for a .osu file, such as a score submission, still has to wait for osu! after it.
osu_file_http_client = httpx.AsyncClient(
    base_url=NekohaMirror.base_url,
    headers={"User-Agent": "Akatsuki-Beatmaps-Service/1.0"},
    timeout=httpx.Timeout(3.0),
)


async def fetch_osu_file_data(beatmap_id: int) -> bytes | None:
    """The file of a beatmap, in any version, or None if Nekoha has none or doesn't answer."""
    try:
        response = await osu_file_http_client.get(f"/api/osu/{beatmap_id}")
        if response.status_code in (404, 451):
            return None
        response.raise_for_status()
        return response.content
    except httpx.HTTPError as exc:
        logging.warning(
            "Failed to fetch beatmap osu file from Nekoha",
            extra={"beatmap_id": beatmap_id, "error": repr(exc)},
        )
        return None
