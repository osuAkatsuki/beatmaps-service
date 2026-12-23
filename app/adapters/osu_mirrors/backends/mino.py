import asyncio
import logging
from collections.abc import AsyncIterator

import httpx
from typing_extensions import override

from app import settings
from app.adapters.osu_mirrors.backends import AbstractBeatmapMirror
from app.adapters.osu_mirrors.backends import BeatmapMirrorResponse
from app.adapters.osu_mirrors.tags import Votes
from app.adapters.osu_mirrors.tags import fetch_votes_on_beatmapset
from app.adapters.osu_mirrors.tags import get
from app.adapters.osu_mirrors.tags import votes_by_beatmap
from app.repositories.beatmap_mirror_requests import MirrorResource

# To stay far below its rate limit, which the downloads of beatmaps count towards too
SECONDS_PER_VOTES_REQUEST = 0.5
# Ranked, approved and loved, which it can only search one at a time
RANKED_STATUSES = (1, 2, 4)
SEARCH_PAGE_SIZE = 100
# Far more than there are
MAX_SEARCH_PAGES = 2_000


class MinoMirror(AbstractBeatmapMirror):
    name = "mino"
    base_url = "https://catboy.best"
    supported_resources = {MirrorResource.OSZ_FILE, MirrorResource.BACKGROUND_IMAGE}
    max_beatmapsets_to_fetch_votes_on = 1_000

    @override
    async def fetch_beatmap_zip_data(
        self,
        beatmapset_id: int,
    ) -> BeatmapMirrorResponse[bytes | None]:
        response: httpx.Response | None = None
        try:
            response = await self.http_client.get(
                f"{self.base_url}/d/{beatmapset_id}",
                headers={"x-ratelimit-key": settings.MINO_INCREASED_RATELIMIT_KEY},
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
                f"{self.base_url}/preview/background/{beatmap_id}",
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
            logging.warning(
                "Failed to fetch beatmap background from catboy.best",
                exc_info=True,
            )
            return BeatmapMirrorResponse(
                data=None,
                is_success=False,
                request_url=str(response.request.url) if response else None,
                status_code=response.status_code if response else None,
                error_message=str(exc),
            )

    @override
    async def fetch_votes_on_ranked_beatmaps(self) -> AsyncIterator[dict[int, Votes]]:
        for status in RANKED_STATUSES:
            for page in range(MAX_SEARCH_PAGES):
                response, _ = await asyncio.gather(
                    get(
                        self.http_client,
                        f"{self.base_url}/api/v2/search",
                        params={
                            "q": "",
                            "status": status,
                            "limit": SEARCH_PAGE_SIZE,
                            "offset": page * SEARCH_PAGE_SIZE,
                        },
                        headers={
                            "x-ratelimit-key": settings.MINO_INCREASED_RATELIMIT_KEY,
                        },
                    ),
                    asyncio.sleep(SECONDS_PER_VOTES_REQUEST),
                )
                beatmapsets = response.json()
                if not beatmapsets:
                    break
                yield votes_by_beatmap(beatmapsets)
            else:
                raise RuntimeError(f"Mino has more than {MAX_SEARCH_PAGES} pages")

    @override
    async def fetch_votes_on_beatmapsets(
        self,
        beatmapset_ids: list[int],
    ) -> AsyncIterator[dict[int, Votes]]:
        for beatmapset_id in beatmapset_ids:
            votes, _ = await asyncio.gather(
                fetch_votes_on_beatmapset(
                    self.http_client,
                    f"{self.base_url}/api/v2/s/{beatmapset_id}",
                    headers={"x-ratelimit-key": settings.MINO_INCREASED_RATELIMIT_KEY},
                ),
                asyncio.sleep(SECONDS_PER_VOTES_REQUEST),
            )
            yield votes


class MinoCentralMirror(MinoMirror):
    name = "mino-germany"
    base_url = "https://central.catboy.best"


class MinoUSMirror(MinoMirror):
    name = "mino-us"
    base_url = "https://us.catboy.best"


class MinoSingaporeMirror(MinoMirror):
    name = "mino-singapore"
    base_url = "https://sg.catboy.best"
