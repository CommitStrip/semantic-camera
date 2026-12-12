<div align="center">

<img src="docs/logo.svg" width="104" alt="Semantic Camera"/>

# Semantic Camera v2

**Budget-aware on-device semantic video event runtime — Linux NVR edition**

[![CI](https://github.com/CommitStrip/semantic-camera/actions/workflows/ci.yml/badge.svg)](https://github.com/CommitStrip/semantic-camera/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-3826%20passed%2C%2031%20skipped-brightgreen)](tests/)

[**English**](README.md) · [**简体中文**](README-CN.md)

</div>

---

A surveillance camera is just "eyes" — it sees but doesn't understand. We give it a brain, but that brain must meet three harsh conditions at once: **fast** (alarm ≤ 1s), **cheap** (nearly zero long-term cost), and **obedient** (every rule is defined by the admin; the system never decides on its own).

Core idea: **events are first-class; uncertain models are wrapped in deterministic engineering**. The fast system (frame-difference gating + RTMDet detection) discovers and records events with or without any admin rule; admin rules only decide what earns extra attention and alarms. The slow system (local VLM) appends clearly-labeled supplementary descriptions to in-progress events — it can never mutate recorded facts, suppress notifications, or lift alarms.

## ✨ Core features

- **Rule-free event discovery** — every appearance becomes a traceable event fact (start / end / reason / immutable initial observation), even with zero zones and zero rules configured
- **Factual notifications first** — every event creates one factual notification; the workbench separates "client displayed" (auto receipt) from "user confirmed" (explicit click), both persisted and restart-safe
- **In-progress semantic updates, safely labeled** — a local VLM appends versioned descriptions (v2, v3, …) with observed/inference split; every model version is presented as "model supplement, may be wrong, verify against evidence" and can never cancel events or alarms
- **Fast/slow layering** — T0 gating 0.4ms per frame → T1 detection on motion → the alarm path has zero model latency; the slow system works within a bounded budget
- **Grid zone selection** — the admin paints cells on the frame to define managed areas
- **Custom alarm templates** — structural conditions evaluated in real time
- **Optional image understanding** — local models or an explicitly configured cloud image API. Cloud use requires consent to send sampled images and prompts and may incur provider charges; enabled requests do not require a separate confirmation dialog each time.
- **First-use environment baseline** — a guided, versioned scene baseline with hash-verified raw frames; recognition never auto-runs and never becomes a rule
- **Events archived as they happen** — SQLite stays fully auditable; the workbench is loopback-only

## 🧭 Product edition

| Edition | Dedicated entry point | Product focus | Release gate |
|---|---|---|---|
| Linux NVR | `python -m scam.linux_nvr` | Always-on service, multi-camera, recording, remote operations, 24h soak | Linux CI + systemd + on-device soak |

The `scam` domain core is shared by the entry points; entry points, defaults and
deployment chains are maintained separately. `python -m scam.nvr` is kept for
legacy deployments only.

Linux operations are covered by the [operations runbook](docs/linux-operations-runbook.md).

## 🚀 Quick start

### Install

```bash
git clone https://github.com/CommitStrip/semantic-camera.git
cd semantic-camera
python -m venv .venv && . .venv/bin/activate
pip install -e ".[detect,vision]"                   # the core needs only numpy; these add detection and video decoding
# optional: pip install -e ".[discover]"   LAN camera discovery (WS-Discovery)
# optional: pip install -e ".[mqtt]"       notification outlet
```

Detection and embedding **weights are not distributed in the package**; fetch them with the script:

```bash
python scripts/fetch_models.py --list                              # manifest and on-disk status
python scripts/fetch_models.py --model rtmdet-n-person             # download + verify against the frozen hash
python scripts/fetch_models.py --verify-local <path> --expect <sha256>   # verify your own export
```

Optional local semantic models (relation model for L2, vision-language model for
L3) are **not distributed with this repository**. You supply them yourself and
are bound by their upstream licenses: InternVL3.5 (Apache-2.0) and
RelateAnything (AGPL-3.0 plus its own model terms). Paths are configured
explicitly; there is no built-in default path.

Model management is one command per step, and the same operations are in the
workbench under **模型管理** (download, verify, select):

```bash
python scripts/model.py list                 # what exists, what is installed, license, missing deps
python scripts/model.py setup internvl-1b    # download → write config → run one real inference
python scripts/model.py verify internvl-1b   # re-run the single real inference (first call includes load)
python scripts/model.py doctor               # check the current configuration and run one inference
python scripts/model.py use-cloud --base-url <url> --model <name>
```

`setup` prints the measured first call (including model load) and the steady
call time, plus the model's actual answer to a two-block probe image — a model
that loads but answers nothing fails instead of passing silently. Download and
verification run as background jobs in the workbench, so a slow download cannot
time out the page or start twice.

Camera configuration starts from [`cameras.example.json`](cameras.example.json)
— copy it to `cameras.json` and replace the placeholder source. Real
`cameras.json` is ignored by Git and must never be committed.

### Linux NVR

```bash
python -m scam.discover        # discover cameras on your LAN (writes a cameras.json draft)
# edit cameras.json: fill in RTSP address and credentials
python -m scam.linux_nvr       # start monitoring + workbench
# open http://127.0.0.1:8600
# the workbench binds localhost only and has no auth — it is never exposed to the LAN;
# remote access: ssh -L 8600:127.0.0.1:8600 <NVR> and open the same address
```

### NVR deployment (systemd)

```bash
bash deploy/install.sh
sudo systemctl enable --now scam-nvr
```

Upgrades, rollbacks and backup/restore are covered by the
[operations runbook](docs/linux-operations-runbook.md), where every destructive
step requires explicit human confirmation.

## 🏗️ Architecture

```
RTSP camera
   │ FrameSource (VUS first, automatic fallback to cv2)
   ▼
┌─────────────── Fast system (per-frame, zero model) ────────────────┐
│ T0 frame gating (0.4ms) → T1 RTMDet (on motion / on patrol)        │
│ → track confirm → grid decision → four-state verdict → alarm ≤ 1s  │
└────────────────────────────────────────────────────────────────────┘
   ▼ motion trigger
┌─────────────── Slow system (budget-controlled, novelty only) ──────┐
│ single execution core: claim CAS · whole-snapshot CAS · one backlog │
│ T2a V-JEPA embedding match → known pattern names itself (zero VLM)  │
│ T2b VLM naming → new-event archive                                  │
└────────────────────────────────────────────────────────────────────┘
   ▼
SQLite, fully auditable
```

## 📊 Measured performance

| Metric | Value | Basis and conditions |
|---|---|---|
| Tests | **3826 passed / 31 skipped / 1 xfailed** | Full suite (2026-10-31, `faeb2691`); CI additionally runs Linux 3.10 / 3.12. Skipped cases are environment-dependent (local model snapshots, symlink policy, optional browser); xfailed are documented known-limitations, not silent passes |
| Alarm latency (structural trigger) | **≤ 1s** | End-to-end assertion in `tests/test_monitor.py`: an alarm must fire within one second of the target entering a managed cell (synthetic frames, detection verdict path) |
| T0 frame gating | **0.39ms per frame** (P95 0.43ms) | 1080p → 96×54 grayscale → gate decision, pure Python; measured over 199 frames |
| T1 detection | RTMDet-n ONNX (Apache-2.0), 320×320 input, ~96–105 fps on CPU | Weights are not distributed; fetch with `scripts/fetch_models.py`. Human-labelled truth on one real night clip (1259 frames, person present in the first 400, empty scene after 437) at threshold 0.30: **11% missed on frames containing a person, 2.9% false positives on the empty scene**. Limitation: a person clipped at the frame edge, or lying/kneeling, is often missed — this is **not** fall detection |
| Client display latency (exploratory) | 5 samples: 2.4–9.5s | Only measured while a browser tab was actively polling (3s cadence); sample size too small for percentiles — exploratory, not a steady-state claim |
| Semantic description quality | **Not verified — risk samples recorded** | Human frame-level review of 5 model outputs: 1 faithful, 4 with errors (scene misidentification, fabricated timestamps, overconfident labels). The UI therefore labels all model output as an unverified supplement |

## ✅ Quality gates

CI runs the Linux job ([workflow](.github/workflows/ci.yml)):

- **test (Linux, Python 3.10 and 3.12)** — deploy script syntax (`bash -n`), single-source systemd unit rendering + `systemd-analyze verify`, full test suite (including Linux service-level smoke), Linux NVR edition contract, release packaging gate (sensitive-surface double gate + reproducible packaging self-check)

Historical CI results do not establish the status of this source or binary
package; run the checks against the exact version being used.

## 📁 Repository layout

```
scam/                    domain core (pure Python)
  config.py              venue profile, fail-closed validation
  gate.py                T0 frame-difference gating
  detector_base.py       shared detector infrastructure (session, classes, NMS)
  rtmdet_detector.py     T1 default detector (RTMDet ONNX)
  track.py               track confirmation
  zones.py               grid zone selection
  verdict.py             four-state verdict
  monitor.py             fast-system monitoring loop
  source.py              camera source (VUS first, cv2 fallback)
  db.py                  SQLite persistence (events / facts / descriptions /
                         notifications / escalations / baselines / zones)
  event facts layer      rule-free event discovery, immutable v1 observation,
                         factual notifications, crash-window backfill
  environment.py         first-use environment baseline
  evidence.py            evidence index and path fencing
  server.py              workbench HTTP (loopback only)
  sinks.py notify.py     alarm sinks and outlets (webhook / MQTT, optional)
  recorder.py            segment recording and retention
  slow_core.py           single slow-system execution core
  health.py nvr.py       health water level; always-on entry
  linux_*.py             operations line: host probe, backup, upgrade, replay,
                         soak, unit rendering
  models.py              dual VLM channels (local / cloud, explicit opt-in)
scripts/                 acceptance, model fetch and verification, offline
                         measurement report
tests/                   pytest (1400+ test cases)
docs/                    operations runbook
```

`scripts/measure_report.py` additionally turns any event database into a
read-only latency/fact measurement report (clock-source aware, integrity
checked, rebuildable).

## 📖 Documentation

| Document | Contents |
|---|---|
| [Operations runbook](docs/linux-operations-runbook.md) | Install / upgrade / rollback / backup and restore, with human confirmation points |

## ⚠️ Known limitations (honest list — v0.1.0-beta)

- **A complete real-camera semantic workflow is not yet accepted.** Camera
  access, object detection and relation inference have component-level evidence;
  these do not establish current-package model quality or a complete user workflow.
- **Semantic description quality is not verified.** In a 5-sample frame-level
  human review, 1 output was faithful and 4 contained errors (scene
  misidentification, fabricated timestamps, overconfident labels). The UI
  therefore presents every model version as an unverified supplement; model
  text can never close events, suppress notifications or lift alarms.
- Linux deploy scripts and unit rendering are covered by CI, but on-host
  operation with real cameras, a 24-hour soak, dual-camera and privacy
  network audits are **not verified**;
- Recording is **off by default**; enable it per camera if you want clip
  evidence.
- Detection and embedding weights are not distributed (`scripts/fetch_models.py`);
  automatic download is refused fail-closed until the hash is frozen.
- The workbench is a single-admin loopback form: no authentication, no
  multi-user; remote access goes through an SSH tunnel.

## 🙏 Acknowledgements

- [VUS](https://github.com/CommitStrip/video-understanding-skill) — the single upstream: perception, budget mechanism and stream service are all reused
- [RTMDet](https://github.com/open-mmlab/mmdetection) — person detection model (Apache-2.0)
- [ollama](https://ollama.com) — local VLM inference
- [Meta AI](https://ai.meta.com) — V-JEPA 2 video representation model (CC-BY-NC 4.0)

## License

Project code: MIT, see [LICENSE](LICENSE). Third-party code, model weights and
other assets retain their respective terms; the project license does not grant
blanket permission to redistribute a bundled package.
