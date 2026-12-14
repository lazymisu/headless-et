import pytest

from headless_et.config import Settings
from headless_et.media.wiring import media_ingestor

pytestmark = pytest.mark.anyio


async def test_no_keys_means_no_media():
    async with media_ingestor(
        Settings(_env_file=None, anthropic_api_key="", transcription_provider="off"), "123:abc"
    ) as media:
        assert media is None


async def test_each_reader_is_enabled_by_its_own_settings():
    s = Settings(_env_file=None, anthropic_api_key="sk-test", transcription_provider="off")
    async with media_ingestor(s, "123:abc") as media:
        assert media is not None
        assert media.can_read("photo") and not media.can_read("voice")

    s = Settings(_env_file=None, anthropic_api_key="", transcription_provider="local")
    async with media_ingestor(s, "123:abc") as media:
        assert media is not None
        assert media.can_read("voice") and not media.can_read("photo")
