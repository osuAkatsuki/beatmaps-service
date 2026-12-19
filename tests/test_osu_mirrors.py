import importlib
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
os.environ.setdefault("MINO_INCREASED_RATELIMIT_KEY", "test")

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
    async def fetch(
        self,
        network: FakeNetwork,
        osu_direct_key: str | None = "secret-key",
    ) -> bytes | None:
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
                osu_direct_key,
            ),
            patch.object(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                autospec=True,
                side_effect=network.handle_async_request,
            ),
        ):
            return await osu_mirrors.fetch_beatmap_zip_data(1)

    async def test_ratelimit_key_is_sent_only_to_osu_direct(self) -> None:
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
        [storage_request] = network.requests_to("storage.osu.direct")
        self.assertNotIn("x-ratelimit-key", storage_request.headers)

    async def test_ratelimit_key_is_not_sent_over_plain_http(self) -> None:
        def redirect_to_plain_http(request: httpx.Request) -> httpx.Response:
            if request.url.scheme == "https":
                return httpx.Response(302, headers={"Location": "http://osu.direct/1"})
            return httpx.Response(200, content=OSZ_DATA)

        network = FakeNetwork({"osu.direct": redirect_to_plain_http})

        data = await self.fetch(network)

        self.assertEqual(data, OSZ_DATA)
        [https_request, http_request] = network.requests_to("osu.direct")
        self.assertEqual(https_request.headers["x-ratelimit-key"], "secret-key")
        self.assertNotIn("x-ratelimit-key", http_request.headers)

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

    async def test_without_ratelimit_key_no_header_is_sent(self) -> None:
        network = FakeNetwork(
            {
                "osu.direct": osu_direct_redirects_to_storage,
                "storage.osu.direct": osu_direct_redirects_to_storage,
            },
        )

        data = await self.fetch(network, osu_direct_key=None)

        self.assertEqual(data, OSZ_DATA)
        for request in network.requests:
            self.assertNotIn("x-ratelimit-key", request.headers)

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


class OsuDirectRatelimitKeySettingTestCase(unittest.TestCase):
    def tearDown(self) -> None:
        importlib.reload(settings)

    def test_missing_key_is_none(self) -> None:
        with patch.dict(os.environ):
            os.environ.pop("OSU_DIRECT_INCREASED_RATELIMIT_KEY", None)
            importlib.reload(settings)

        self.assertIsNone(settings.OSU_DIRECT_INCREASED_RATELIMIT_KEY)

    def test_key_is_stripped_of_surrounding_whitespace(self) -> None:
        with patch.dict(
            os.environ,
            {"OSU_DIRECT_INCREASED_RATELIMIT_KEY": " secret-key\n"},
        ):
            importlib.reload(settings)

        self.assertEqual(settings.OSU_DIRECT_INCREASED_RATELIMIT_KEY, "secret-key")

    def test_empty_key_is_none(self) -> None:
        with patch.dict(os.environ, {"OSU_DIRECT_INCREASED_RATELIMIT_KEY": ""}):
            importlib.reload(settings)

        self.assertIsNone(settings.OSU_DIRECT_INCREASED_RATELIMIT_KEY)


if __name__ == "__main__":
    unittest.main()
