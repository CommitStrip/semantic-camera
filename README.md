<div align="center">

<img src="docs/logo.svg" width="104" alt="Semantic Camera"/>

# Semantic Camera

**A local-first event recorder for cameras — Windows 11 Workstation**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Version **0.1.0** (`[project].version` in [pyproject.toml](pyproject.toml)) — development build, not a release.

[**English**](README.md) · [**简体中文**](README-CN.md)

</div>

---

A camera only sees; it does not tell you what happened. This project records what
happens on a camera stream as durable, auditable **events** on one machine, and keeps
every record checkable against the frames that produced it.

Design rule: **events are facts; model output is a supplement.** The fast path
(frame-difference gating + object detection) discovers and records events whether or
not any admin rule exists; rules only decide what earns an alarm. A vision-language
model can append clearly labelled descriptions to an in-progress event, and can never
close an event, suppress a notification or lift an alarm.

## ✅ What works today — the installable scope

The part you can rely on with a current build:

1. install the package, and open the workbench;
2. add a camera (RTSP address, local camera index, or a video file);
3. leave it running unattended;
4. events are discovered and written to SQLite — no zone and no rule required;
5. the evidence stored for an event matches the fact recorded for it.

Everything outside that line is optional and **off by default**:

- **Image understanding (L3 semantic description)** — a fresh configuration is
  written with `l3.enabled = false`. Enabling it needs either a local model
  directory or an explicitly configured cloud endpoint.
- **Incremental understanding** (`l3.incremental`) — off by default.
- **L2 relation enhancement** — off by default; it runs only when a camera
  configuration enables it and the model material is present.
- **Recording** — off by default; enable it per camera if you want clip evidence.

**A detection model is the precondition for monitoring.** Without one the system
shows the picture but produces no events and no notifications. See the
Models section below.

## 🧭 One product, one entry point

| Entry point | Intended use | Current status |
|---|---|---|
| `python -m scam.win11` | local interactive use, first-use setup, event and evidence review, desktop packaging | development build; **unsigned**, built with the installer's test identity — read the Known not done section below before use |

The desktop shell (`desktop/win11/`) drives the same entry point.
`python -m scam.nvr` stays as the assembly-level entry (`scam.win11 --legacy`
selects it explicitly); new deployments do not need to reference it.

The Windows setup, backup, uninstall and cloud-privacy details are in the
[Windows user guide (Chinese)](docs/windows-user-guide.md).

## 🚀 Install

### From source (both editions)

Python 3.10 or newer is required (see `requires-python` in
[pyproject.toml](pyproject.toml)).

```bash
git clone https://github.com/CommitStrip/semantic-camera.git
cd semantic-camera
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[detect,vision]"                   # core needs only numpy; these add detection and video decoding
# optional: pip install -e ".[discover]"   LAN camera discovery (WS-Discovery)
# optional: pip install -e ".[mqtt]"       notification outlet
```

The Windows helper [deploy/install-win11.ps1](deploy/install-win11.ps1) automates the
same path for developers: it checks Python >= 3.10, creates `.venv`, installs
numpy / opencv-python-headless / onnxruntime / pillow, prepares
`%LOCALAPPDATA%\semantic-camera` as the data directory and writes
`start-nvr.bat`. Then start with [deploy/start-win11.bat](deploy/start-win11.bat)
or `python -m scam.win11`.

### Windows desktop package

```bat
python packaging\build_win11.py --check-deps     :: build dependencies and versions
python packaging\build_win11.py                  :: PyInstaller one-dir + zip
```

The build produces `dist/win11/语义摄像头/` (entry `语义摄像头.exe`) and the
archive `语义摄像头-win11-<version>.zip`, plus `win11-manifest.json` with per-file
SHA-256 so a package can be re-checked offline (`--verify <zip>`).

The installer script [packaging/windows/semantic-camera.iss](packaging/windows/semantic-camera.iss)
needs **Inno Setup 6 at compile time only**; the package does not ship the compiler.
It installs per user into `{localappdata}\Programs\SemanticCamera` (no UAC, no
Program Files), creates a Start Menu shortcut, offers an optional desktop shortcut
(unchecked by default), registers a normal uninstall entry, installs no service and
adds no autostart. The script carries **two app identities**: the production
`Default` identity and an isolated `Test` identity selected with
`/DTestMode=1` (separate name, install directory and uninstall entry). The package
currently produced is the **Test** identity.

## 🧠 Models — the one step that decides whether you get events

**Without a detection model there are no events and no notifications.** Pick one of
the two paths below and finish it before expecting anything to happen.

**(a) The package already contains the detector.** The first-use wizard prefills the
model path; press next and monitoring starts.

**(b) The detector is not bundled** (this is the default, and the only option when
building from this source tree). Fetch it once:

```bash
python scripts/fetch_models.py --list                       # manifest and on-disk status
python scripts/fetch_models.py --model rtmdet-n-person      # download + verify against the frozen hash
```

The download is placed only after the SHA-256 matches; a mismatch is refused. Then
open the workbench model panel (**模型管理**) and select `rtmdet-n-person` as the
detector. To use your own export instead:
`python scripts/fetch_models.py --verify-local <path> --expect <sha256>`.

A build that bundles the model requires
`packaging/MODEL-PROVENANCE.json` (name, version, url, license, sha256, source);
`build_win11.py --with-model` refuses to build without it. That file is not present
in this tree, so a build from this source always takes path (b).

Optional understanding models (relation model for L2, vision-language model for L3)
are **not distributed**; you supply them and are bound by their upstream licenses —
InternVL3.5 (Apache-2.0) and RelateAnything (AGPL-3.0 plus its own model terms).
Paths are configured explicitly; there is no built-in default path.

```bash
python scripts/model.py list                 # what exists, what is installed, license, missing deps
python scripts/model.py setup internvl-1b    # download -> write config -> run one real inference
python scripts/model.py verify internvl-1b   # re-run the single real inference
python scripts/model.py doctor               # check the current configuration and run one inference
```

Detector accuracy measured on one night clip (1259 frames, threshold 0.30):
**11% missed on frames containing a person, 2.9% false positives on the empty
scene**, ~96–105 fps on CPU. A person clipped at the frame edge, or lying/kneeling,
is often missed — this is **not** fall detection. One clip is not a general claim.

## 🧩 System dependencies

| Component | Needed for | Shipped with the Windows package? |
|---|---|---|
| .NET 8 Desktop Runtime (`Microsoft.WindowsDesktop.App 8.x`) | the desktop shell | **No — install it yourself.** The installer only detects it and offers the official download page; it never downloads or installs automatically |
| Microsoft Edge WebView2 Evergreen Runtime | the desktop shell's UI | **No — install it yourself.** Same detection-and-offer behaviour |
| Python 3.10+ | the source-install path only | **No.** The PyInstaller package embeds its own interpreter and does not need a system Python |
| Inno Setup 6 | compiling the installer | **No — compile time only** |

## ⚠️ Known not done

1. **The installer is not code-signed, and the current package uses the test
   identity.** The script defines two app identities — production `Default` and
   isolated `Test`; the package built today is `Test`, so it installs under its
   own name, directory and uninstall entry and does not stand in for a production
   release.
2. **Understanding quality on a real camera is not accepted.** The sample is
   extremely small (3 descriptions / 40 frames / 1 fps); the understanding quality
   gate is still open.
3. **The net benefit of the L2 enhancement is undetermined.** Across repeated
   same-condition comparisons the sign of the wall-clock difference keeps flipping,
   so no saving and no speed-up is claimed.
4. **No 24-hour run has been verified.** Dual-camera and real-RTSP L3/L4 end-to-end
   are unverified as well; with a real camera only L1/L2 have been exercised.
5. **The understanding path still carries weight to be removed later**: defensive
   branches, modules left behind by features that were deleted but are still
   referenced at runtime, and remains of earlier designs.
6. **Windows system notifications are not connected.** Today the workbench shows an
   in-page banner and writes an automatic receipt; the notification centre is not
   wired up.
7. **The workbench listens on 127.0.0.1 only and has no authentication.** Remote
   access requires an SSH tunnel: `ssh -L 8600:127.0.0.1:8600 <host>`.

## 🔒 Privacy boundary

- By default no data leaves the machine: SQLite, evidence, recordings and profiles
  stay local.
- Cloud image understanding is off unless you configure it explicitly and agree to
  send sampled images and prompts; it may incur provider charges, and once enabled
  the runtime sends requests per configuration rather than asking every time. Local
  inference needs no cloud API.
- The workbench binds loopback only and has no authentication.
- Notification outlets (MQTT / webhook) start only when an administrator configures
  them, with a minimal fixed payload (no credentials, no paths).
- `cameras.json` holds camera credentials; it is Git-ignored and must never be
  committed.

## ↩️ Uninstall and rollback

- Uninstall from Windows "Installed apps". User data in
  `%LOCALAPPDATA%\semantic-camera` is **not** removed; external models, recordings
  and custom paths are outside the installer's scope and are kept.
- Rollback = start the previous directory or package again. The database is not
  rewritten backwards; schema migration is forward-only and refuses a downgrade.
- Configuration and data are decoupled from the code, so an upgrade or rollback does
  not touch them.

## 📁 Repository layout (main paths)

```
scam/                    domain core (pure Python): gating, detection, tracking,
                         zones, verdict, event facts, semantic updates, SQLite,
                         workbench HTTP, recording, product entry (win11)
desktop/win11/           WebView2 desktop shell (C#)
packaging/               Windows build script, installer script, third-party notices
deploy/                  Windows developer install/start scripts and acceptance wrapper
scripts/                 model fetch/verify, acceptance and measurement tooling
tests/                   pytest suite
docs/                    operations runbook and Windows user guide
```

## License

Project code is MIT, see [LICENSE](LICENSE). Third-party code, model weights and
other assets keep their own terms; the project license does not grant blanket
permission to redistribute a bundled package.