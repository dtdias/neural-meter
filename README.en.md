<p align="center">
  <img src="docs/assets/hero-en.png" alt="NeuralMeter: Claude Code, Codex CLI and Antigravity usage and quotas on Windows" width="100%">
</p>

<p align="center">
  <a href="https://github.com/dtdias/neural-meter/releases/download/v0.4.4/NeuralMeter-Setup-0.4.4.exe"><img alt="Download NeuralMeter 0.4.4 for Windows" src="https://img.shields.io/badge/Download%20NeuralMeter%200.4.4%20for%20Windows-0078D4?style=for-the-badge&logo=windows&logoColor=white"></a>
</p>

<p align="center"><sub>Per-user installer · Windows 11 x64 · NeuralMeter-Setup-0.4.4.exe (≈48 MiB) · portable: <a href="https://github.com/dtdias/neural-meter/releases/download/v0.4.4/NeuralMeter.exe">NeuralMeter.exe</a> · <a href="https://github.com/dtdias/neural-meter/releases/latest">other options and SHA-256</a></sub></p>

<p align="center">
  <a href="https://github.com/dtdias/neural-meter/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/dtdias/neural-meter?label=release&color=22c55e"></a>
  <a href="https://github.com/dtdias/neural-meter/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/dtdias/neural-meter/total?color=38bdf8"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-3b82f6"></a>
  <img alt="Windows 11 x64" src="https://img.shields.io/badge/Windows-11%20x64-0078D4">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB">
</p>

<p align="center"><a href="README.md">Português</a> · <b>English</b></p>

<p align="center">
  <a href="https://github.com/dtdias/neural-meter/releases/download/v0.4.4/NeuralMeter-Setup-0.4.4.exe"><b>Download</b></a> ·
  <a href="#features">Features</a> ·
  <a href="#privacy">Privacy</a> ·
  <a href="#development">Development</a>
</p>

Track **Claude Code**, **Codex CLI** and **Antigravity** usage and quotas in a local dashboard and an always-visible HUD. NeuralMeter does not send prompts, does not start inference, and reads a source only after you authorize it.

## Features

| | |
|---|---|
| 📊 **Local dashboard** | KPIs, 30-day per-model series, model share and hourly tokens. |
| 🎛️ **HUD and tray** | Translucent cards with quota rings, in expanded and compact modes. |
| 🔐 **Per-source consent** | Each source is authorized separately. Revoking clears only that source's data. |
| 👁️ **Displayed sources** | Choose which sources appear in the HUD and the Dashboard. Hiding does not disconnect or stop reading. |
| 🧭 **Explicit origin** | Official quota when the provider reports it. Missing data is shown as unavailable, never as `0%`. |
| 🎨 **Three themes** | Graphite, Light and Aurora. Rings change color by usage level. |
| 🏠 **Local only** | HTTP interface on `127.0.0.1`, local SQLite database, and no cloud backend. |

## Screenshots

| Dashboard · Graphite theme | Dashboard · Light theme |
|---|---|
| <img src="docs/images/dashboard-dark.png" alt="Graphite dashboard with KPIs and charts"> | <img src="docs/images/dashboard-light.png" alt="Light dashboard with KPIs and charts"> |

| Expanded HUD | Compact HUD |
|---|---|
| <img src="docs/images/hud-expanded.png" alt="Expanded HUD with Claude Code and Codex CLI quotas"> | <img src="docs/images/hud-compact.png" alt="Compact HUD with quotas"> |

<sub>Screenshots use synthetic data: no personal data and no real accounts.</sub>

## Installation

Download the files from the [latest release page](https://github.com/dtdias/neural-meter/releases/latest):

- **[`NeuralMeter-Setup-0.4.4.exe`](https://github.com/dtdias/neural-meter/releases/download/v0.4.4/NeuralMeter-Setup-0.4.4.exe)**: per-user installer, no administrator rights, installs to `%LOCALAPPDATA%\Programs\NeuralMeter`. The desktop shortcut and starting with Windows are optional and unchecked by default.
- **`NeuralMeter.exe`**: portable executable, no installation.

Verify the file with the SHA-256 published in the [release notes](docs/release-notes/RELEASE_NOTES_0.4.4.md#verificação-de-integridade) (the notes are in Portuguese):

```powershell
Get-FileHash -Algorithm SHA256 .\NeuralMeter-Setup-0.4.4.exe
```

**Requirements**

- Windows 11, 64-bit.
- For each source, Claude Code, Codex CLI or Antigravity installed and signed in outside NeuralMeter. NeuralMeter does not install or sign in to these CLIs.
- Default browser, to open the dashboard.

To uninstall, use Settings → Apps → NeuralMeter. Data in `%LOCALAPPDATA%\NeuralMeter` stays until you delete it.

## Getting started

1. Open NeuralMeter from the Start menu or by running `NeuralMeter.exe`. The HUD and the dashboard start together. The dashboard opens at `http://127.0.0.1:8766`.
2. In **Connections**, authorize each source separately. Detecting an installed CLI does not authorize any reading.
3. Choose the theme and period. The theme is a visual preference and does not enable collection.

| Option | Effect |
|---|---|
| `--no-browser` | Does not open the browser. The HUD and dashboard keep running. |
| `--port 0` | Picks a free port automatically. |
| `--port PORT` | Uses another local port (default `8766`). |

## Supported sources

| Source | Quota | Local history (opt-in) | Requirement |
|---|---|---|---|
| **Claude Code** | Official 5-hour and 7-day windows, through the existing local OAuth session. | Per-model usage counters. Conversation text is not stored or shown. | Claude Code installed and signed in. |
| **Codex CLI** | Official windows through the app-server, read-only. | Per-model usage counters. | Codex CLI installed and signed in. |
| **Antigravity** | Quota reported by the Antigravity service, queried with `agy usage --json` only after you explicitly connect or refresh. Without a compatible response, the state is shown as unavailable. | Estimate from characters, marked with `~`, from allowed history layouts. | Antigravity CLI installed. |

Not supported sources: standalone Gemini CLI and ChatGPT Web.

## How it works

```mermaid
flowchart LR
  A[Claude Code] --> S
  B[Codex CLI] --> S
  C[Antigravity CLI] --> S
  S[Local service<br/>per-source consent] --> D[HTTP dashboard<br/>127.0.0.1]
  S --> H[HUD and tray<br/>same process]
  D --> N[Browser]
```

One local service reads only the authorized sources. The dashboard and the HUD show the same source and consent state.

## Privacy

- The HTTP interface listens only on `127.0.0.1`. It is not reachable from the local network.
- No prompt is sent and no inference is started.
- Quota queries happen only after explicit consent, stored per source.
- Credentials, raw identity and conversation text are not written to settings, the HUD or SQLite.
- After a startup failure, NeuralMeter writes a local `startup-error.log` with the error trace.
- NeuralMeter does not sign in, does not refresh tokens, does not edit CLI configuration files and does not scan ports.
- Your data stays in `%LOCALAPPDATA%\NeuralMeter`.

## Development

Requirements: Windows, Python 3.12 or newer, and [`uv`](https://docs.astral.sh/uv/).

```powershell
uv sync
uv run neuralmeter
uv run pytest
uv run ruff check .
uv run python scripts/build_exe.py --smoke
uv run python scripts/build_installer.py
```

<details>
<summary>Additional checks</summary>

```powershell
uv run neuralmeter --self-test
uv run ruff format --check .
uv run python scripts/perf_web_check.py --json
uv run --with playwright python scripts/browser_e2e.py
```

- `perf_web_check.py` measures CPU, memory and loopback HTTP latency. It does not measure provider latency or browser rendering.
- `browser_e2e.py` uses Playwright's bundled headless Chromium and temporary synthetic fixtures, with no personal browser profile and no real provider.
- `build_installer.py` produces only the Setup. Without Inno Setup installed, it exits with code 2 and shows how to install it.

</details>

## Project layout

| Path | Contents |
|---|---|
| `src/neuralmeter/` | Core, source readers, local service (`web.py`) and HUD/tray (`ui/`). |
| `src/neuralmeter/web_assets/` | Dashboard: HTML, CSS and locally bundled ES modules. |
| `packaging/` | PyInstaller spec and Inno Setup script. |
| `scripts/` | Builds, E2E, performance and release smoke checks. |
| `tests/` | pytest suite. |
| `docs/` | Release notes, images and README heroes. |
| `assets/` | Source logo and VectorCraft hero sources. |

Project documents: [`prd.md`](prd.md) (requirements), [`progress.md`](progress.md) (progress) and [`AGENTS.md`](AGENTS.md) (development instructions).

## License

Released under the [MIT license](LICENSE).
