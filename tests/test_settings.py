import importlib
import os
import unittest
from unittest.mock import patch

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


class OsuDirectKeyTestCase(unittest.TestCase):
    def tearDown(self) -> None:
        importlib.reload(settings)

    def test_whitespace_around_key_is_removed(self) -> None:
        with patch.dict(
            os.environ,
            {"OSU_DIRECT_INCREASED_RATELIMIT_KEY": " some-key\r\n"},
        ):
            importlib.reload(settings)

        self.assertEqual(settings.OSU_DIRECT_INCREASED_RATELIMIT_KEY, "some-key")

    def test_missing_key_stops_the_service(self) -> None:
        # A local .env would put the key back when settings loads it.
        with patch.dict(os.environ), patch("dotenv.load_dotenv"):
            del os.environ["OSU_DIRECT_INCREASED_RATELIMIT_KEY"]

            with self.assertRaises(KeyError):
                importlib.reload(settings)


if __name__ == "__main__":
    unittest.main()
