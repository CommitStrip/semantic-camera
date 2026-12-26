"""Developer ID signing and notarization for macOS release artifacts."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shlex
import stat
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Mapping


REQUIRED_RELEASE_ENV = (
    "MACOS_CERTIFICATE_P12_BASE64",
    "MACOS_CERTIFICATE_PASSWORD",
    "APPLE_API_KEY_P8_BASE64",
    "APPLE_API_KEY_ID",
    "APPLE_API_ISSUER_ID",
)
BASE64_RELEASE_ENV = (
    "MACOS_CERTIFICATE_P12_BASE64",
    "APPLE_API_KEY_P8_BASE64",
)
THIN_MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
}
THIN_MACHO_HEADER_SIZES = {
    b"\xfe\xed\xfa\xce": 28,
    b"\xce\xfa\xed\xfe": 28,
    b"\xfe\xed\xfa\xcf": 32,
    b"\xcf\xfa\xed\xfe": 32,
}
FAT_MACHO_MAGICS = {
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}
CODE_BUNDLE_SUFFIXES = {".app", ".appex", ".bundle", ".framework", ".plugin", ".xpc"}
EXECUTABLE_BUNDLE_SUFFIXES = {".app", ".appex", ".xpc"}
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def missing_release_credentials(env: Mapping[str, str] | None = None) -> list[str]:
    values = os.environ if env is None else env
    return [name for name in REQUIRED_RELEASE_ENV if not values.get(name)]


def validate_release_credentials(env: Mapping[str, str] | None = None) -> None:
    values = os.environ if env is None else env
    missing = missing_release_credentials(values)
    if missing:
        raise ValueError(
            "Missing required GitHub Actions secrets: " + ", ".join(missing)
        )
    for name in BASE64_RELEASE_ENV:
        try:
            encoded = "".join(values[name].split())
            decoded = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{name} must contain valid base64 data") from exc
        if not decoded:
            raise ValueError(f"{name} decoded to an empty file")


def read_project_version() -> str:
    text = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise ValueError("Could not read project version from pyproject.toml")
    return match.group(1)


def validate_release_tag(tag: str, version: str | None = None) -> None:
    expected = f"v{version or read_project_version()}"
    if tag != expected:
        raise ValueError(
            f"Release tag {tag!r} does not match project version {expected!r}"
        )


def _run(
    command: list[str],
    description: str,
    *,
    sensitive_values: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode:
        output = (result.stdout + result.stderr).strip()
        for value in sensitive_values:
            if value:
                output = output.replace(value, "[REDACTED]")
        raise RuntimeError(f"{description} failed: {output[-4000:]}")
    return result


def _is_macho(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
            if magic in THIN_MACHO_MAGICS:
                return path.stat().st_size >= THIN_MACHO_HEADER_SIZES[magic]
            if magic not in FAT_MACHO_MAGICS:
                return False

            endian = "<" if magic in {b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"} else ">"
            is_64 = magic in {b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}
            count_bytes = handle.read(4)
            if len(count_bytes) != 4:
                return False
            count = struct.unpack(f"{endian}I", count_bytes)[0]
            if not 1 <= count <= 16:
                return False

            file_size = path.stat().st_size
            entry_size = 32 if is_64 else 20
            if 8 + count * entry_size > file_size:
                return False
            for _ in range(count):
                entry = handle.read(entry_size)
                if len(entry) != entry_size:
                    return False
                if is_64:
                    offset = struct.unpack(f"{endian}Q", entry[8:16])[0]
                    size = struct.unpack(f"{endian}Q", entry[16:24])[0]
                else:
                    offset, size = struct.unpack(f"{endian}II", entry[8:16])
                if size < 4 or offset + size > file_size:
                    return False
                current = handle.tell()
                handle.seek(offset)
                thin_magic = handle.read(4)
                if (
                    thin_magic not in THIN_MACHO_MAGICS
                    or size < THIN_MACHO_HEADER_SIZES[thin_magic]
                ):
                    return False
                handle.seek(current)
            return True
    except OSError:
        return False


def _macho_files(app_path: Path) -> list[Path]:
    return sorted(
        (path for path in app_path.rglob("*") if _is_macho(path)),
        key=lambda path: (len(path.parts), str(path)),
        reverse=True,
    )


def _nested_code_bundles(app_path: Path) -> list[Path]:
    bundles = [
        path
        for path in app_path.rglob("*")
        if path.is_dir()
        and not path.is_symlink()
        and path.suffix in CODE_BUNDLE_SUFFIXES
        and path != app_path
    ]
    return sorted(bundles, key=lambda path: (len(path.parts), str(path)), reverse=True)


def codesign_app(app_path: Path, identity: str) -> None:
    app_path = app_path.resolve()
    if not app_path.is_dir() or app_path.suffix != ".app":
        raise ValueError(f"Expected an existing .app bundle, got {app_path}")

    for path in _macho_files(app_path):
        command = ["codesign", "--force", "--timestamp"]
        if path.stat().st_mode & stat.S_IXUSR:
            command.extend(["--options", "runtime"])
        command.extend(["--sign", identity, str(path)])
        _run(command, f"Signing {path.relative_to(app_path)}")

    for bundle in _nested_code_bundles(app_path):
        command = ["codesign", "--force", "--timestamp"]
        if bundle.suffix in EXECUTABLE_BUNDLE_SUFFIXES:
            command.extend(["--options", "runtime"])
        command.extend(["--sign", identity, str(bundle)])
        _run(command, f"Signing {bundle.relative_to(app_path)}")

    _run(
        [
            "codesign",
            "--force",
            "--options",
            "runtime",
            "--timestamp",
            "--sign",
            identity,
            str(app_path),
        ],
        "Signing main app bundle",
    )
    for path in _macho_files(app_path):
        _run(
            ["codesign", "--verify", "--strict", "--verbose=2", str(path)],
            f"Verifying {path.relative_to(app_path)}",
        )
    _run(
        ["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app_path)],
        "Verifying app signature",
    )


def _load_signing_identity(keychain: Path) -> str:
    output = _run(
        ["security", "find-identity", "-v", "-p", "codesigning", str(keychain)],
        "Finding Developer ID signing identity",
    ).stdout
    identities = re.findall(r'^\s*\d+\)\s+([A-F0-9]{40}) "([^"]+)"$', output, re.MULTILINE)
    matches = [fingerprint for fingerprint, name in identities
               if name.startswith("Developer ID Application: ")]
    if len(matches) != 1:
        raise RuntimeError(
            "The imported certificate must provide exactly one valid "
            "Developer ID Application identity"
        )
    return matches[0]


def _create_dmg(app_path: Path, dmg_path: Path) -> None:
    dmg_path.parent.mkdir(parents=True, exist_ok=True)
    if dmg_path.exists():
        dmg_path.unlink()
    with tempfile.TemporaryDirectory(prefix="scam-macos-dmg-") as temp_dir:
        staging = Path(temp_dir) / "staging"
        staging.mkdir()
        _run(
            ["ditto", str(app_path), str(staging / app_path.name)],
            "Copying signed app into DMG staging area",
        )
        (staging / "Applications").symlink_to("/Applications")
        _run(
            [
                "hdiutil",
                "create",
                "-volname",
                "SemanticCamera",
                "-srcfolder",
                str(staging),
                "-ov",
                "-format",
                "UDZO",
                str(dmg_path),
            ],
            "Creating DMG",
        )


def _submit_for_notarization(
    path: Path,
    *,
    api_key_path: Path,
    values: Mapping[str, str],
    description: str,
) -> None:
    submission = _run(
        [
            "xcrun",
            "notarytool",
            "submit",
            str(path),
            "--key",
            str(api_key_path),
            "--key-id",
            values["APPLE_API_KEY_ID"],
            "--issuer",
            values["APPLE_API_ISSUER_ID"],
            "--wait",
            "--output-format",
            "json",
        ],
        description,
        sensitive_values=(values["APPLE_API_KEY_ID"], values["APPLE_API_ISSUER_ID"]),
    )
    try:
        response = json.loads(submission.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Notary service returned invalid JSON") from exc
    status = response.get("status")
    if status != "Accepted":
        submission_id = response.get("id")
        raise RuntimeError(
            f"Notarization was not accepted (status={status!r}, "
            f"submission_id={submission_id!r})"
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sign_notarize_release(
    app_path: Path,
    *,
    tag: str,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    values = os.environ if env is None else env
    validate_release_credentials(values)
    validate_release_tag(tag)
    if platform.system() != "Darwin":
        raise RuntimeError("macOS release signing must run on macOS")
    if platform.machine().lower() not in {"arm64", "aarch64"}:
        raise RuntimeError("macOS release build must run on Apple Silicon (arm64)")

    app_path = app_path.resolve()
    if not app_path.is_dir() or app_path.suffix != ".app":
        raise ValueError(f"Expected an existing .app bundle, got {app_path}")

    version = read_project_version()
    arch = "arm64"
    dmg_path = app_path.parent / f"SemanticCamera-{version}-macos-{arch}.dmg"
    checksum_path = dmg_path.with_suffix(dmg_path.suffix + ".sha256")

    with tempfile.TemporaryDirectory(prefix="scam-macos-sign-") as temp_dir:
        temp = Path(temp_dir)
        keychain = temp / "release.keychain-db"
        p12_path = temp / "developer-id.p12"
        api_key_path = temp / "AuthKey.p8"
        app_zip_path = temp / f"SemanticCamera-{version}.zip"
        keychain_password = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        p12_password = values["MACOS_CERTIFICATE_PASSWORD"]
        original_keychains = shlex.split(
            _run(
                ["security", "list-keychains", "-d", "user"],
                "Reading existing keychain search list",
            ).stdout.replace("\n", " ")
        )

        p12_path.write_bytes(base64.b64decode(
            "".join(values["MACOS_CERTIFICATE_P12_BASE64"].split()),
            validate=True,
        ))
        api_key_path.write_bytes(base64.b64decode(
            "".join(values["APPLE_API_KEY_P8_BASE64"].split()),
            validate=True,
        ))
        p12_path.chmod(0o600)
        api_key_path.chmod(0o600)

        _run(
            ["security", "create-keychain", "-p", keychain_password, str(keychain)],
            "Creating temporary signing keychain",
            sensitive_values=(keychain_password,),
        )
        try:
            _run(
                ["security", "set-keychain-settings", "-lut", "21600", str(keychain)],
                "Configuring temporary signing keychain",
            )
            _run(
                [
                    "security",
                    "list-keychains",
                    "-d",
                    "user",
                    "-s",
                    str(keychain),
                    *original_keychains,
                ],
                "Adding temporary signing keychain to search list",
            )
            _run(
                ["security", "unlock-keychain", "-p", keychain_password, str(keychain)],
                "Unlocking temporary signing keychain",
                sensitive_values=(keychain_password,),
            )
            _run(
                [
                    "security",
                    "import",
                    str(p12_path),
                    "-k",
                    str(keychain),
                    "-P",
                    p12_password,
                    "-T",
                    "/usr/bin/codesign",
                ],
                "Importing Developer ID certificate",
                sensitive_values=(p12_password,),
            )
            _run(
                [
                    "security",
                    "set-key-partition-list",
                    "-S",
                    "apple-tool:,apple:",
                    "-s",
                    "-k",
                    keychain_password,
                    str(keychain),
                ],
                "Authorizing codesign to use the keychain identity",
                sensitive_values=(keychain_password,),
            )
            identity = _load_signing_identity(keychain)
            codesign_app(app_path, identity)
            _run(
                [
                    "ditto",
                    "-c",
                    "-k",
                    "--keepParent",
                    str(app_path),
                    str(app_zip_path),
                ],
                "Preparing app archive for notarization",
            )
            _submit_for_notarization(
                app_zip_path,
                api_key_path=api_key_path,
                values=values,
                description="Submitting app for notarization",
            )
            _run(["xcrun", "stapler", "staple", "--verbose", app_path],
                 "Stapling app notarization ticket")
            _run(["xcrun", "stapler", "validate", "--verbose", app_path],
                 "Validating app notarization ticket")
            _run(
                ["spctl", "--assess", "--type", "execute", "--verbose=2", str(app_path)],
                "Gatekeeper app assessment",
            )

            _create_dmg(app_path, dmg_path)
            _run(
                ["codesign", "--force", "--timestamp", "--sign", identity, str(dmg_path)],
                "Signing DMG",
            )
            _run(
                ["codesign", "--verify", "--strict", "--verbose=2", str(dmg_path)],
                "Verifying DMG signature",
            )
            _submit_for_notarization(
                dmg_path,
                api_key_path=api_key_path,
                values=values,
                description="Submitting DMG for notarization",
            )
            _run(["xcrun", "stapler", "staple", "--verbose", dmg_path],
                 "Stapling DMG notarization ticket")
            _run(["xcrun", "stapler", "validate", "--verbose", dmg_path],
                 "Validating DMG notarization ticket")
            _run(
                [
                    "spctl",
                    "--assess",
                    "--type",
                    "open",
                    "--context",
                    "context:primary-signature",
                    "--verbose=2",
                    str(dmg_path),
                ],
                "Gatekeeper DMG assessment",
            )
            with tempfile.TemporaryDirectory(prefix="scam-macos-mounted-") as mount_dir:
                mounted_app = Path(mount_dir) / app_path.name
                _run(
                    [
                        "hdiutil",
                        "attach",
                        "-readonly",
                        "-nobrowse",
                        "-mountpoint",
                        mount_dir,
                        str(dmg_path),
                    ],
                    "Mounting notarized DMG for content verification",
                )
                try:
                    _run(
                        [
                            "codesign",
                            "--verify",
                            "--deep",
                            "--strict",
                            "--verbose=2",
                            str(mounted_app),
                        ],
                        "Verifying app inside notarized DMG",
                    )
                    _run(
                        [
                            "xcrun",
                            "stapler",
                            "validate",
                            "--verbose",
                            mounted_app,
                        ],
                        "Validating app ticket inside notarized DMG",
                    )
                    _run(
                        [
                            "spctl",
                            "--assess",
                            "--type",
                            "execute",
                            "--verbose=2",
                            str(mounted_app),
                        ],
                        "Gatekeeper assessment of app inside notarized DMG",
                    )
                finally:
                    subprocess.run(
                        ["hdiutil", "detach", mount_dir],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                    )
        finally:
            if original_keychains:
                subprocess.run(
                    [
                        "security",
                        "list-keychains",
                        "-d",
                        "user",
                        "-s",
                        *original_keychains,
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
            subprocess.run(
                ["security", "delete-keychain", str(keychain)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

    digest = _sha256(dmg_path)
    checksum_path.write_text(f"{digest}  {dmg_path.name}\n", encoding="ascii")
    return dmg_path, checksum_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sign and notarize a macOS release DMG")
    parser.add_argument("--check-credentials", action="store_true")
    parser.add_argument("--app", type=Path)
    parser.add_argument("--tag")
    args = parser.parse_args(argv)

    try:
        validate_release_credentials()
        if args.tag:
            validate_release_tag(args.tag)
        if args.check_credentials:
            print("Apple signing and notarization credentials are configured.")
            return 0
        if not args.app or not args.tag:
            parser.error("--app and --tag are required unless --check-credentials is used")
        dmg_path, checksum_path = sign_notarize_release(args.app, tag=args.tag)
        print(f"Signed and notarized release artifacts: {dmg_path}, {checksum_path}")
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"macOS release blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
