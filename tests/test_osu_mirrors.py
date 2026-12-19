import os
import unittest
from collections.abc import Callable
from unittest.mock import AsyncMock
from unittest.mock import patch

import httpx

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "8081")
os.environ.setdefault("CODE_HOTRELOAD", "false")
os.environ.setdefault("OSU_API_V2_CLIENT_ID", "test")
os.environ.setdefault("OSU_API_V2_CLIENT_SECRET", "test")
os.environ.setdefault("OSU_API_V1_API_KEYS_POOL", "test")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASS", "test")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "3306")
os.environ.setdefault("DB_NAME", "test")
os.environ.setdefault("AWS_S3_ENDPOINT_URL", "test")
os.environ.setdefault("AWS_S3_REGION_NAME", "test")
os.environ.setdefault("AWS_S3_BUCKET_NAME", "test")
os.environ.setdefault("AWS_S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DISCORD_BEATMAP_UPDATES_WEBHOOK_URL", "test")
os.environ.setdefault("OSU_DIRECT_INCREASED_RATELIMIT_KEY", "test")

from app import settings
from app.adapters import osu_mirrors
from app.adapters.osu_mirrors.backends.nekoha import NekohaMirror
from app.adapters.osu_mirrors.backends.osu_direct import OsuDirectMirror
from app.repositories.beatmap_mirror_requests import MirrorResource

OSZ_DATA = b"PK\x03\x04 beatmapset"
OSU_DIRECT_DOWNLOAD_URL = "https://osu.direct/api/d/1"
OSU_DIRECT_STORAGE_URL = "https://storage.osu.direct/1.osz?signature=abc"
NEKOHA_DOWNLOAD_URL = "https://mirror.nekoha.moe/api/beatmapsets/1/download"

Handler = Callable[[httpx.Request], httpx.Response]


def osu_direct_redirects_to_storage(request: httpx.Request) -> httpx.Response:
    if str(request.url) == OSU_DIRECT_DOWNLOAD_URL:
        return httpx.Response(302, headers={"Location": OSU_DIRECT_STORAGE_URL})
    if str(request.url) == OSU_DIRECT_STORAGE_URL:
        return httpx.Response(200, content=OSZ_DATA)
    return httpx.Response(404)


def nekoha_serves_zip(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=OSZ_DATA)


def answer_with(status_code: int, content: bytes = b"") -> Handler:
    return lambda request: httpx.Response(status_code, content=content)


def time_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


class FakeNetwork:
    """Answers every outgoing HTTP request by host, and records them."""

    def __init__(self, handlers_by_host: dict[str, Handler]) -> None:
        self.handlers_by_host = handlers_by_host
        self.requests: list[httpx.Request] = []

    async def handle_async_request(
        self,
        transport: httpx.AsyncHTTPTransport,
        request: httpx.Request,
    ) -> httpx.Response:
        self.requests.append(request)
        return self.handlers_by_host[request.url.host](request)

    def requests_to(self, host: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == host]


class OsuMirrorsTestCase(unittest.TestCase):
    def test_cheesegull_beatmap_metadata_uses_only_supporting_mirrors(self) -> None:
        mirrors = osu_mirrors.get_available_mirrors(MirrorResource.CHEESEGULL_BEATMAP)

        self.assertEqual([mirror.name for mirror in mirrors], ["osu_direct"])

    def test_cheesegull_beatmapset_metadata_uses_only_supporting_mirrors(self) -> None:
        mirrors = osu_mirrors.get_available_mirrors(
            MirrorResource.CHEESEGULL_BEATMAPSET,
        )

        self.assertEqual([mirror.name for mirror in mirrors], ["osu_direct"])


class FetchBeatmapZipDataTestCase(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, network: FakeNetwork) -> bytes | None:
        mirrors = [OsuDirectMirror(), NekohaMirror()]
        with (
            patch.object(osu_mirrors, "BEATMAP_MIRRORS", mirrors),
            patch.object(
                osu_mirrors.beatmap_mirror_requests,
                "create",
                AsyncMock(),
            ),
            patch.object(
                settings,
                "OSU_DIRECT_INCREASED_RATELIMIT_KEY",
                "secret-key",
            ),
            patch.object(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                autospec=True,
                side_effect=network.handle_async_request,
            ),
        ):
            return await osu_mirrors.fetch_beatmap_zip_data(1)

    async def test_ratelimit_key_is_sent_to_osu_direct(self) -> None:
        network = FakeNetwork(
            {
                "osu.direct": osu_direct_redirects_to_storage,
                "storage.osu.direct": osu_direct_redirects_to_storage,
            },
        )

        data = await self.fetch(network)

        self.assertEqual(data, OSZ_DATA)
        [osu_direct_request] = network.requests_to("osu.direct")
        self.assertEqual(osu_direct_request.headers["x-ratelimit-key"], "secret-key")

    async def test_ratelimit_key_is_not_sent_to_nekoha(self) -> None:
        network = FakeNetwork(
            {
                "osu.direct": answer_with(429),
                "mirror.nekoha.moe": nekoha_serves_zip,
            },
        )

        data = await self.fetch(network)

        self.assertEqual(data, OSZ_DATA)
        [nekoha_request] = network.requests_to("mirror.nekoha.moe")
        self.assertEqual(str(nekoha_request.url), NEKOHA_DOWNLOAD_URL)
        self.assertNotIn("x-ratelimit-key", nekoha_request.headers)

    async def test_only_first_mirror_is_asked_when_it_succeeds(self) -> None:
        network = FakeNetwork(
            {
                "osu.direct": osu_direct_redirects_to_storage,
                "storage.osu.direct": osu_direct_redirects_to_storage,
                "mirror.nekoha.moe": nekoha_serves_zip,
            },
        )

        data = await self.fetch(network)

        self.assertEqual(data, OSZ_DATA)
        self.assertEqual(network.requests_to("mirror.nekoha.moe"), [])

    async def test_second_mirror_is_asked_when_first_cannot_serve(self) -> None:
        first_mirror_answers: dict[str, Handler] = {
            "429": answer_with(429),
            "404": answer_with(404),
            "timeout": time_out,
            "200 that isn't a zip": answer_with(200, b"<html>error</html>"),
        }
        for case, osu_direct_answer in first_mirror_answers.items():
            with self.subTest(case):
                network = FakeNetwork(
                    {
                        "osu.direct": osu_direct_answer,
                        "mirror.nekoha.moe": nekoha_serves_zip,
                    },
                )

                data = await self.fetch(network)

                self.assertEqual(data, OSZ_DATA)
                self.assertEqual(len(network.requests_to("osu.direct")), 1)
                self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 1)

    async def test_beatmapset_no_mirror_has_is_not_found(self) -> None:
        network = FakeNetwork(
            {
                "osu.direct": answer_with(404),
                "mirror.nekoha.moe": answer_with(404),
            },
        )

        data = await self.fetch(network)

        self.assertIsNone(data)
        self.assertEqual(len(network.requests), 2)


def nekoha_lacks_every_fourth_set(request: httpx.Request) -> httpx.Response:
    beatmapset_id = int(request.url.path.split("/")[3])
    if beatmapset_id % 4 == 0:
        return httpx.Response(404)
    return httpx.Response(200, content=OSZ_DATA)


class MirrorWithoutBeatmapsetTestCase(unittest.IsolatedAsyncioTestCase):
    """A "not found" counts against a mirror only when another mirror served it."""

    def setUp(self) -> None:
        # Nekoha answers faster than osu.direct, so it's asked first
        self.nekoha = NekohaMirror()
        self.nekoha.health.latency_ema = 0.2
        self.osu_direct = OsuDirectMirror()
        self.osu_direct.health.latency_ema = 1.7
        self.osu_direct.health.latency_ema_alpha = 0.0

    async def download(self, network: FakeNetwork, beatmapset_ids: range) -> None:
        with (
            patch.object(
                osu_mirrors,
                "BEATMAP_MIRRORS",
                [self.nekoha, self.osu_direct],
            ),
            patch.object(
                osu_mirrors.beatmap_mirror_requests,
                "create",
                AsyncMock(),
            ),
            patch.object(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                autospec=True,
                side_effect=network.handle_async_request,
            ),
        ):
            for beatmapset_id in beatmapset_ids:
                await osu_mirrors.fetch_beatmap_zip_data(beatmapset_id)

    async def test_mirror_that_has_nothing_is_shut_off(self) -> None:
        network = FakeNetwork(
            {
                "mirror.nekoha.moe": answer_with(404),
                "osu.direct": answer_with(200, OSZ_DATA),
            },
        )

        await self.download(network, range(1, 11))
        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 10)

        await self.download(network, range(11, 21))
        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 10)
        self.assertEqual(len(network.requests_to("osu.direct")), 20)

    async def test_mirror_that_lacks_some_sets_stays_in_use(self) -> None:
        network = FakeNetwork(
            {
                "mirror.nekoha.moe": nekoha_lacks_every_fourth_set,
                "osu.direct": answer_with(200, OSZ_DATA),
            },
        )

        await self.download(network, range(1, 1001))

        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 1000)
        self.assertEqual(len(network.requests_to("osu.direct")), 250)

    async def test_mirror_that_lacks_nine_sets_in_a_row_stays_in_use(self) -> None:
        def nekoha_lacks_first_nine_sets(request: httpx.Request) -> httpx.Response:
            beatmapset_id = int(request.url.path.split("/")[3])
            if beatmapset_id <= 9:
                return httpx.Response(404)
            return httpx.Response(200, content=OSZ_DATA)

        network = FakeNetwork(
            {
                "mirror.nekoha.moe": nekoha_lacks_first_nine_sets,
                "osu.direct": answer_with(200, OSZ_DATA),
            },
        )

        await self.download(network, range(1, 21))

        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 20)

    async def test_mirror_that_has_nothing_is_shut_off_while_another_fails_at_times(
        self,
    ) -> None:
        def osu_direct_fails_every_fifth_set(request: httpx.Request) -> httpx.Response:
            beatmapset_id = int(request.url.path.split("/")[3])
            if beatmapset_id % 5 == 0:
                return httpx.Response(429)
            return httpx.Response(200, content=OSZ_DATA)

        network = FakeNetwork(
            {
                "mirror.nekoha.moe": answer_with(404),
                "osu.direct": osu_direct_fails_every_fifth_set,
            },
        )

        await self.download(network, range(1, 31))

        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 12)

    async def test_mirror_lacking_sets_stays_in_use_for_other_resources(self) -> None:
        # Here osu.direct is the faster one, so it's asked first
        self.nekoha.health.latency_ema = 1.7
        self.nekoha.health.latency_ema_alpha = 0.0
        self.osu_direct.health.latency_ema = 0.2
        network = FakeNetwork(
            {
                "osu.direct": answer_with(404),
                "mirror.nekoha.moe": answer_with(200, OSZ_DATA),
            },
        )

        await self.download(network, range(1, 11))

        with patch.object(
            osu_mirrors,
            "BEATMAP_MIRRORS",
            [self.nekoha, self.osu_direct],
        ):
            osz_mirrors = osu_mirrors.get_available_mirrors(MirrorResource.OSZ_FILE)
            background_mirrors = osu_mirrors.get_available_mirrors(
                MirrorResource.BACKGROUND_IMAGE,
            )
        self.assertEqual([mirror.name for mirror in osz_mirrors], ["nekoha"])
        self.assertEqual([mirror.name for mirror in background_mirrors], ["osu_direct"])

    async def test_mirror_that_lacks_sets_while_racing_another_stays_in_use(
        self,
    ) -> None:
        network = FakeNetwork(
            {
                "mirror.nekoha.moe": nekoha_lacks_every_fourth_set,
                "osu.direct": answer_with(200, OSZ_DATA),
            },
        )

        with (
            patch.object(
                osu_mirrors,
                "BEATMAP_MIRRORS",
                [self.nekoha, self.osu_direct],
            ),
            patch.object(
                osu_mirrors.beatmap_mirror_requests,
                "create",
                AsyncMock(),
            ),
            patch.object(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                autospec=True,
                side_effect=network.handle_async_request,
            ),
        ):
            for beatmapset_id in range(4, 84, 4):
                await osu_mirrors.fetch_with_fallback(
                    resource=MirrorResource.OSZ_FILE,
                    resource_id=beatmapset_id,
                    fetch_func=lambda m, set_id=beatmapset_id: m.fetch_beatmap_zip_data(
                        set_id,
                    ),
                    hedge_count=2,
                )

        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 20)

    async def test_sets_no_mirror_has_shut_off_no_mirror(self) -> None:
        network = FakeNetwork(
            {
                "mirror.nekoha.moe": answer_with(404),
                "osu.direct": answer_with(404),
            },
        )

        await self.download(network, range(1, 21))

        self.assertEqual(len(network.requests_to("mirror.nekoha.moe")), 20)
        self.assertEqual(len(network.requests_to("osu.direct")), 20)


if __name__ == "__main__":
    unittest.main()
