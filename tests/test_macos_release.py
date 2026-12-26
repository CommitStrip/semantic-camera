from __future__ import annotations

import base64
import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from scam import macos_release


def _valid_release_env() -> dict[str, str]:
    return {
        "MACOS_CERTIFICATE_P12_BASE64": base64.b64encode(b"certificate").decode(),
        "MACOS_CERTIFICATE_PASSWORD": "certificate-password",
        "APPLE_API_KEY_P8_BASE64": base64.b64encode(b"private-key").decode(),
        "APPLE_API_KEY_ID": "KEY123",
        "APPLE_API_ISSUER_ID": "issuer-id",
    }


def _write_macho(path: Path, *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 28)
    if executable:
        path.chmod(0o755)


def test_missing_release_credentials_lists_names_only():
    missing = macos_release.missing_release_credentials({})

    assert missing == list(macos_release.REQUIRED_RELEASE_ENV)
    assert all(value not in " ".join(missing) for value in _valid_release_env().values())


def test_validate_release_credentials_checks_base64():
    env = _valid_release_env()
    env["APPLE_API_KEY_P8_BASE64"] = "not-base64"

    with pytest.raises(ValueError, match="APPLE_API_KEY_P8_BASE64"):
        macos_release.validate_release_credentials(env)


def test_validate_release_credentials_accepts_complete_environment():
    macos_release.validate_release_credentials(_valid_release_env())


def test_validate_release_credentials_accepts_wrapped_base64():
    env = _valid_release_env()
    encoded = env["APPLE_API_KEY_P8_BASE64"]
    env["APPLE_API_KEY_P8_BASE64"] = encoded[:4] + "\n" + encoded[4:]

    macos_release.validate_release_credentials(env)


def test_release_tag_must_match_project_version():
    macos_release.validate_release_tag("v0.2.1", "0.2.1")

    with pytest.raises(ValueError, match="does not match"):
        macos_release.validate_release_tag("v0.2.2", "0.2.1")


def test_notarization_rejects_non_accepted_status(tmp_path, monkeypatch):
    monkeypatch.setattr(
        macos_release,
        "_run",
        lambda *_args, **_kwargs: SimpleNamespace(
            stdout=json.dumps({"status": "Invalid", "id": "submission-1"}),
            stderr="",
            returncode=0,
        ),
    )

    with pytest.raises(RuntimeError, match="submission-1"):
        macos_release._submit_for_notarization(
            tmp_path / "app.zip",
            api_key_path=tmp_path / "key.p8",
            values=_valid_release_env(),
            description="submit",
        )


def test_external_command_failure_redacts_sensitive_values(monkeypatch):
    monkeypatch.setattr(
        macos_release.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            stdout="private-value",
            stderr="",
            returncode=1,
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        macos_release._run(
            ["security", "import"],
            "Importing certificate",
            sensitive_values=("private-value",),
        )

    assert "private-value" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_macho_detection_recognizes_arm64_and_universal_headers(tmp_path):
    arm_binary = tmp_path / "arm-binary"
    universal_binary = tmp_path / "universal-binary"
    plain_file = tmp_path / "plain"
    arm_binary.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 28)
    universal_binary.write_bytes(
        struct.pack(">IIiiIII", 0xCAFEBABE, 1, 0x0100000C, 0, 28, 32, 0)
        + b"\xcf\xfa\xed\xfe"
        + b"\x00" * 28
    )
    plain_file.write_bytes(b"\x7fELF")

    assert macos_release._is_macho(arm_binary)
    assert macos_release._is_macho(universal_binary)
    assert not macos_release._is_macho(plain_file)


def test_codesign_app_signs_nested_code_before_outer_bundle(tmp_path, monkeypatch):
    app = tmp_path / "SemanticCamera.app"
    main_executable = app / "Contents" / "MacOS" / "SemanticCamera"
    framework = app / "Contents" / "Frameworks" / "Example.framework"
    framework_binary = framework / "Versions" / "A" / "Example"
    backend = app / "Contents" / "Resources" / "backend" / "backend"
    _write_macho(main_executable, executable=True)
    _write_macho(framework_binary)
    _write_macho(backend, executable=True)

    commands: list[list[str]] = []

    def fake_run(command, _description, **_kwargs):
        commands.append(command)
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(macos_release, "_run", fake_run)
    macos_release.codesign_app(app, "identity-hash")

    signed_targets = [Path(command[-1]) for command in commands if command[0] == "codesign"]
    assert signed_targets[-1] == app
    assert signed_targets.index(framework_binary) < signed_targets.index(framework)
    assert signed_targets.index(backend) < signed_targets.index(app)
    main_sign = next(
        command
        for command in commands
        if command[0] == "codesign" and "--sign" in command and command[-1] == str(app)
    )
    assert "--options" in main_sign
    assert "runtime" in main_sign
