<div align="center">

<img src="docs/logo.svg" width="160" alt="Semantic Camera"/>

English · [简体中文](README-CN.md) · [Windows User Guide (Chinese)](docs/windows-user-guide.md)

[![CI](https://github.com/CommitStrip/semantic-camera/actions/workflows/ci.yml/badge.svg)](https://github.com/CommitStrip/semantic-camera/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.2.0-blue)](https://github.com/CommitStrip/semantic-camera/releases)
[![Tests](https://img.shields.io/badge/tests-4400%2B%20passed-brightgreen)](https://github.com/CommitStrip/semantic-camera/actions)

**Turn what happens on camera into facts · 把摄像头画面里的"发生了什么"记成事实**

</div>

---

A camera only **sees**; it does not tell you what happened. Semantic Camera records what happens on a camera stream as **durable, auditable events**, entirely on one machine — and keeps every record checkable against the frames that produced it.

The design rule is **events are facts; model output is a supplement**: the fast path (frame-difference gating + object detection) discovers and records events whether or not any admin rule exists, and rules only decide what earns an alarm. A vision-language model can append clearly labelled descriptions to an in-progress event, but can **never close an event, suppress a notification or lift an alarm**.

## ✨ Core Features

- **Rule-free event discovery** — frame-difference gating plus object detection finds and persists changes; no zone and no rule required. Rules only decide what is worth alarming on.
- **Zero-model alert path** — the alarm chain is detection + grid rules only. Understanding models never participate, so a missing model cannot break monitoring.
- **Immutable event facts** — the initial observation is written once and never rewritten; later understanding appends versioned descriptions you can always compare against history.
- **Dual notification facts** — "shown to the client" (automatic receipt) and "confirmed by the user" (explicit click) stay separate, both persisted, idempotent and restart-safe.
- **No lost accounts on crash** — startup closes leftover records by last-activity time, then a bounded CAS re-check runs after the grace window, backfilling exactly once.
- **Checkable evidence** — the frames stored for an event can be compared against the fact recorded for it; tampering is detected byte-for-byte.
- **First-use environment baseline** — a wizard-driven, versioned scene baseline with source-frame hash verification and history endpoints.
- **Private by default** — SQLite, evidence, recordings and pattern profiles all stay local; the workbench binds loopback only.
- **Single-machine deliverable** — WebView2 desktop shell + PyInstaller-frozen backend + Inno Setup installer; one package is enough to run.

## 📦 Installation

### Desktop installer (end users)

Download `SemanticCamera-Setup-0.2.0.exe` from
[Releases](https://github.com/CommitStrip/semantic-camera/releases) and run it.
It installs per user into `{localappdata}\Programs\SemanticCamera` by default; any
directory works, and choosing a protected location such as `Program Files` reinstalls
itself elevated so the app still runs. No service, no autostart.

> ⚠️ The installer is **unsigned** (Windows will warn about an unknown publisher) and is
> currently built with the installer's **Test** identity.

### From source (developers)

```bash
git clone https://github.com/CommitStrip/semantic-camera.git
cd semantic-camera
python -m venv .venv && . .venv/Scripts/activate

pip install -e ".[detect,vision]"    # core needs only numpy; these add detection and video decoding
pip install -e ".[discover]"         # optional: LAN camera discovery (WS-Discovery)
pip install -e ".[mqtt]"             # optional: notification outlet
pip install -e ".[local-model]"      # optional: local VLM stack (torch/torchvision/transformers)
```

The Windows helper `deploy/install-win11.ps1` automates the same path: Python ≥ 3.10
check, `.venv` creation, dependency install, `%LOCALAPPDATA%\semantic-camera` data
directory and a generated `start-nvr.bat`.

### System dependencies

| Component | Needed for | Shipped with the package? |
|---|---|---|
| .NET 8 Desktop Runtime | the desktop shell | **Yes.** The shell is published self-contained |
| Microsoft Edge WebView2 Evergreen | the shell's UI | **Yes.** The installer bundles the official bootstrapper and installs it silently |
| Python 3.10+ | the source-install path only | **No.** The PyInstaller package embeds its interpreter |
| Inno Setup 6 | compiling the installer | **No — compile time only** |

## 🧠 Models — the one step that decides whether you get events

**Without a detection model there are no events and no notifications.** This is a
precondition for monitoring, not an option.

```bash
python scripts/fetch_models.py --list                       # manifest and on-disk status
python scripts/fetch_models.py --model rtmdet-n-person      # download + verify against the frozen hash
```

A download is placed only after the SHA-256 matches; a mismatch is refused. Then pick
`rtmdet-n-person` in the workbench **model panel**. To use your own export:
`python scripts/fetch_models.py --verify-local <path> --expect <sha256>`.

A build that bundles the model requires `packaging/MODEL-PROVENANCE.json` (name,
version, url, license, sha256, source); `build_win11.py --with-model` refuses to build
without it.

Optional understanding models are **not distributed**; you supply them and are bound by
their upstream licenses. Local understanding runs through a generic Hugging Face
transformers channel (`AutoProcessor` + `generate`) that is **not tied to one model
family**: Qwen-VL series (Qwen-VL / Qwen2.5-VL / Qwen3-VL), InternVL, MiniCPM-V and other
standard-interface models all plug in, and switching models usually needs no code change.

Paths are configured explicitly; there is no built-in default. Local inference never
leaves the machine.

```bash
python scripts/model.py list                 # what exists, what is installed, license, missing deps
python scripts/model.py setup internvl-1b    # catalog model: download -> write config -> run one inference
python scripts/model.py doctor               # check the current configuration and run one inference
```

Models outside the catalog (for example a Qwen vision model you downloaded yourself) do
not go through `pull`: point the workbench model panel at the directory instead, as
described next.

To wire up a local model: download a Qwen vision model (or any other standard-interface
model) to this machine, then point the model panel on the workbench **Settings** page at
its directory and select it — it is registered as an available model. `scripts/model.py`
exposes the same capability on the command line for batch or automated use.

Measured on this machine: a local vision model runs about 2.8 s/frame on CPU,
resolution does not change the cost, and parallelism gives no gain; a cloud vision
model runs about 5 s/frame. Local versus cloud is a choice about whether frames
may leave the machine.

Detector accuracy on one night clip (1259 frames, threshold 0.30): **11% missed on
frames containing a person, 2.9% false positives on the empty scene**, ~96–105 fps on
CPU. A person clipped at the frame edge, or lying/kneeling, is often missed — this is
**not** fall detection. One clip is not a general claim.

## 🚀 Quick Start

```bash
# 1. Start monitoring (the first run opens the camera onboarding wizard)
python -m scam.win11

# the desktop app uses the same entry point: just double-click 语义摄像头.exe

# 2. Open the workbench (loopback only; tunnel for remote access)
#    http://127.0.0.1:8600
ssh -L 8600:127.0.0.1:8600 <host>

# 3. Acceptance and measurement
python scripts/measure_report.py --db %LOCALAPPDATA%/semantic-camera/storage/events-v3.db
python scripts/pkg_soak.py --exe build/staging/语义摄像头.exe   # packaged-binary soak
```

## 🏗️ How It Works

```mermaid
flowchart LR
    SRC["Video / RTSP / Camera"] --> GATE["T0 gate<br/>frame diff · sub-ms"]
    GATE -->|changed| DET["T1 detect<br/>RTMDet · motion-triggered"]
    DET --> RULE["Verdict<br/>grid rules · alarm ≤1s · zero model"]
    DET --> OBS["Object observations<br/>source identity · evidence"]
    RULE --> FACT["📋 Event facts<br/>immutable initial observation"]
    OBS --> FACT
    FACT --> UI["🖥 Workbench<br/>timeline · detail · notifications"]
    FACT -.->|off by default| L2["T2a/b relations & understanding<br/>embedding · VLM"]
    L2 -.->|append, never rewrite| FACT2["Supplemental descriptions<br/>versioned · labelled uncertain"]
    FACT2 --> UI
```

| Layer | Content | Default | Notes |
|---|---|---|---|
| T0 | Frame-difference gating | **on** | Sub-millisecond per frame; decides whether to look |
| T1 | Object detection (RTMDet) | **needs model** | Without a model only gating runs |
| Verdict | Grid-rule alarms | **on** | Structural conditions; alarm path has zero models |
| Facts | Event facts + initial observation | **on** | Immutable, auditable, evidence-backed |
| T2a | Embedding comparison (relations) | off | Requires explicit opt-in and model material |
| T2b | VLM understanding | off | Needs a local model or an explicit cloud endpoint |
| T3 | Habituation | off | Lowers long-run understanding cost |

## 📁 Repository Layout

```
scam/                      domain core (pure Python, 141 modules)
  gate.py                  T0 frame-difference gating (with trajectory criterion)
  motion_verdict.py        model verdict when the gate cannot decide if motion matters
  rtmdet_detector.py       T1 RTMDet detection adapter
  convergence_factory.py   runtime wiring for all layers
  win11_convergence.py     watch runtime (cameras, events, understanding, push)
  verdict.py, zones.py     grid verdict and zones
  db.py                    SQLite schema (four-layer event truth)
  event_store.py           event store (migration pinning, idempotency, lifecycle)
  event_projector.py       observations -> event facts projection
  evidence.py              evidence assets (hash, refs, path fence)
  server.py, server_routes.py, server_state.py   workbench HTTP (API + embedded UI)
  ui/                      workbench frontend (plain JS, no build chain)
  recorder.py              segmented recording (off by default)
  understanding_worker.py  understanding worker (segment descriptions, timeline, L4)
  understanding_layers.py  layered L3/L4 orchestration and in-event incremental reading
  l3_narrative.py          L4 narrative over the whole timeline
  hf_vlm.py                generic transformers vision channel (any model family)
  local_openai_l3.py       local OpenAI-compatible endpoint (Ollama / llama.cpp)
  l2_unlimited_svg.py      L2 visual-structure enhancement (MIT)
  slow_path.py             slow-system abstraction
  win11*.py                Windows delivery chain: entry, convergence runtime,
                           desktop bridge, first-use setup, L2/L3/L4, acceptance
desktop/win11/             WebView2 desktop shell (C#, self-contained publish)
packaging/                 PyInstaller build, Inno Setup installer, third-party notices
deploy/                    Windows install/start scripts, R3 native-restart wrapper
scripts/                   model fetch/verify, acceptance, measurement, soak, benchmark
tests/                     pytest suite (4400+)
docs/                      Windows user guide, logo
```

## ⚠️ Known Not Done

1. **The installer is unsigned and currently uses the test identity.** The script defines
   `Default` and `Test` app identities; the package built today is `Test`, so it installs
   under its own name, directory and uninstall entry and does not stand in for a
   production release.
2. **Understanding quality on a real camera is not accepted.** The sample is extremely
   small (3 descriptions / 40 frames / 1 fps); the quality gate stays open.
3. **The net benefit of L2 enhancement is undetermined.** The sign of the wall-clock
   difference keeps flipping across same-condition runs; no saving and no speed-up is
   claimed.
4. **No 24-hour run has been verified.** Dual-camera and real-RTSP L3/L4 end-to-end are
   unverified; with a real camera only L1/L2 have been exercised.
5. **Windows system notifications are not connected.** Today there is only an in-page
   banner plus an automatic receipt.
6. **The workbench listens on 127.0.0.1 only and has no authentication.** Remote access
   needs an SSH tunnel.
7. **Model text is not fact.** The UI always labels it "model supplemental description,
   possibly wrong, check against evidence"; model text can never close an event,
   suppress a notification or lift an alarm.
8. **Three test failures are pre-existing** and unrelated to this first release: two
   browser tests need `SCAM_CANDIDATE_SCREENSHOT_DIR`; one event-store watermark
   assertion has a numeric mismatch.

## 🔒 Privacy Boundary

- By default no data leaves the machine: SQLite, evidence, recordings and pattern
  profiles stay local.
- Cloud image understanding is off unless you configure it explicitly and agree to send
  sampled images and prompts; it may incur provider charges, and once enabled the runtime
  sends requests per configuration rather than asking every time. Local inference needs
  no cloud API.
- Notification outlets (MQTT / webhook) start only when an administrator configures them,
  with a minimal fixed payload (no credentials, no paths).
- `cameras.json` holds camera credentials; it is Git-ignored and must never be committed.

## ↩️ Uninstall and Rollback

- Uninstall from Windows "Installed apps". User data in
  `%LOCALAPPDATA%\semantic-camera` is **not** removed; external models, recordings and
  custom paths are outside the installer's scope and are kept.
- Rollback = start the previous directory or package again. The database is not rewritten
  backwards; schema migration is forward-only and refuses a downgrade.
- Configuration and data are decoupled from the code, so an upgrade or rollback does not
  touch them.

## 🙏 Acknowledgements

- [vus / video-understanding-skill](https://github.com/CommitStrip/video-understanding-skill) —
  the upstream for change observations (the project's only upstream).
- [RTMDet](https://github.com/open-mmlab/mmdetection) — object detection. Weights are
  distributed separately under their own terms; the path is set explicitly.
- [Transformers](https://github.com/huggingface/transformers) (Apache-2.0) — the generic
  local vision-model layer: `AutoProcessor` + `generate`, so Qwen-VL series, InternVL,
  MiniCPM-V and other standard-interface models plug in without locking to one family.
  Weights are not distributed and follow their own upstream terms.
- [Unlimited-SVG](https://github.com/PaddlePaddle/PaddleMIX) (MIT) — L2 visual-structure
  enhancement.
- [RelateAnything / relsgg](https://huggingface.co/maelic/relsgg-vits16plus) (AGPL-3.0 plus
  model terms) — optional L2 relation backend, not distributed.
- [OpenCV](https://opencv.org/) (Apache-2.0),
  [onnxruntime](https://github.com/microsoft/onnxruntime) (MIT),
  [SQLite](https://sqlite.org/) (Public Domain),
  [Inno Setup](https://jrsoftware.org/isinfo.php).

## License

MIT © 2026
