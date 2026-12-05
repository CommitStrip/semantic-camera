import os

import pytest

from scam.editions import WIN11_WORKSTATION, get_edition, platform_error


def test_single_edition_identity_and_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert get_edition() is WIN11_WORKSTATION
    assert get_edition("win11") is WIN11_WORKSTATION
    assert WIN11_WORKSTATION.default_db() == os.path.join(
        str(tmp_path), "semantic-camera", "storage", "scam.db")
    assert WIN11_WORKSTATION.default_config() == os.path.join(
        str(tmp_path), "semantic-camera", "cameras.json")


def test_unknown_edition_is_rejected():
    with pytest.raises(ValueError):
        get_edition("not-a-product")


def test_edition_platform_guard():
    assert platform_error(WIN11_WORKSTATION, "win32") is None
    assert "Windows 11" in platform_error(WIN11_WORKSTATION, "darwin")
