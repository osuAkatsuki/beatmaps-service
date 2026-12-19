from typing import Any

import httpx
from typing_extensions import override

from app import settings
from app.adapters.osu_mirrors.backends import AbstractBeatmapMirror
from app.adapters.osu_mirrors.backends import BeatmapMirrorResponse
from app.common_models import CheesegullBeatmap
from app.common_models import CheesegullBeatmapset
from app.repositories.beatmap_mirror_requests import MirrorResource


class OsuDirectMirror(AbstractBeatmapMirror):
    name = "osu_direct"
    base_url = "https://osu.direct"
    supported_resources = {
        MirrorResource.OSZ_FILE,
        MirrorResource.BACKGROUND_IMAGE,
        MirrorResource.CHEESEGULL_BEATMAP,
        MirrorResource.CHEESEGULL_BEATMAPSET,
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.http_client.event_hooks["request"].append(
            self._send_ratelimit_key_only_to_osu_direct,
        )

    async def _send_ratelimit_key_only_to_osu_direct(
        self,
        request: httpx.Request,
    ) -> None:
        # Runs for every redirect hop too, as httpx copies headers to them:
        # downloads redirect to a storage host that must not get the key.
        osu_direct_url = httpx.URL(self.base_url)
        is_to_osu_direct = (
            request.url.scheme == osu_direct_url.scheme
            and request.url.host == osu_direct_url.host
            and request.url.port == osu_direct_url.port
        )
        if is_to_osu_direct and settings.OSU_DIRECT_INCREASED_RATELIMIT_KEY is not None:
            request.headers["x-ratelimit-key"] = (
                settings.OSU_DIRECT_INCREASED_RATELIMIT_KEY
            )
        else:
            request.headers.pop("x-ratelimit-key", None)

    @override
    async def fetch_one_cheesegull_beatmap(
        self,
        beatmap_id: int,
    ) -> BeatmapMirrorResponse[CheesegullBeatmap | None]:
        response: httpx.Response | None = None
        try:
            response = await self.http_client.get(
                f"{self.base_url}/api/b/{beatmap_id}",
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
                data=CheesegullBeatmap.model_validate(response.json()),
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

    @override
    async def fetch_one_cheesegull_beatmapset(
        self,
        beatmapset_id: int,
    ) -> BeatmapMirrorResponse[CheesegullBeatmapset | None]:
        response: httpx.Response | None = None
        try:
            response = await self.http_client.get(
                f"{self.base_url}/api/s/{beatmapset_id}",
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
                data=CheesegullBeatmapset.model_validate(response.json()),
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

    @override
    async def fetch_beatmap_zip_data(
        self,
        beatmapset_id: int,
    ) -> BeatmapMirrorResponse[bytes | None]:
        response: httpx.Response | None = None
        try:
            response = await self.http_client.get(
                f"{self.base_url}/api/d/{beatmapset_id}",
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

    @override
    async def fetch_beatmap_background_image(
        self,
        beatmap_id: int,
    ) -> BeatmapMirrorResponse[bytes | None]:
        response: httpx.Response | None = None
        try:
            response = await self.http_client.get(
                f"{self.base_url}/api/media/background/{beatmap_id}",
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
