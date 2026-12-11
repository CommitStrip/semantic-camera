import os

from scam.editions import LINUX_NVR, get_edition, platform_error


def test_editions_have_independent_identity_and_defaults():
    assert get_edition("linux-nvr") is LINUX_NVR
    assert get_edition(None) is LINUX_NVR
    assert LINUX_NVR.default_db() == os.path.join(".", "storage", "scam.db")
    assert LINUX_NVR.default_config() == "cameras.json"


def test_edition_platform_guards():
    assert platform_error(LINUX_NVR, "linux") is None
    assert "Linux" in platform_error(LINUX_NVR, "darwin")
