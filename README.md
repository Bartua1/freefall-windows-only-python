# Freefall Python — Windows Pure-Python Edition

A pure-Python, zero-telemetry, bring-your-own-key (BYOK) voice-and-screen agent for **Windows**:

- **Pure Python & minimal dependencies**: Only **2 external packages** (`Pillow` and `faster-whisper`). Zero vendor SDKs, zero `httpx`, zero `pywin32`, zero `sounddevice`, zero `mss`, zero Rust or Swift binaries.
- **Native Windows integration via stdlib `ctypes`**:
  - Screen capture via Win32 GDI `BitBlt` / `GetDIBits` (`PrintWindow` for Private per-app capture)
  - Mouse & keyboard injection via Win32 `SendInput` with `OUR_TAG` isolation
  - Listen-only `WH_KEYBOARD_LL` / `WH_MOUSE_LL` user-takeover & `Esc` x2 kill switch
  - Live 16 kHz microphone capture via Win32 `winmm.dll`
  - Pure-stdlib `tkinter` Control Panel + transparent click-through Overlay
- **Offline Faster-Whisper in `/models`**:
  - Reads CTranslate2 Whisper models strictly from `<project>/models/` with `local_files_only=True`
  - Forces `HF_HUB_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `DO_NOT_TRACK=1`
- **Bring Your Own Key (BYOK) + OpenAI Connector + Proxy**:
  - Uses pure-stdlib `urllib.request` + `ssl` for `/v1/chat/completions` streaming and `/v1/models`
  - Configurable `base_url`, `model`, `api_key` / `api_key_env`, HTTP/HTTPS `proxy` (with auth), `no_proxy`, `verify_ssl`, and custom corporate `ca_bundle`
- **Zero Telemetry & Strict Egress Containment**:
  - No hardcoded external AI URLs, no remote model catalogs, no auto-updater, and local session recording is **OFF by default**
  - Outbound HTTP requests are strictly limited to the origin(s) you configured; HTTP 3xx redirects are refused

## Installation (Windows)

```powershell
git clone <your-repo-url>
cd freefall-python
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install .
```

## Setup Local Faster-Whisper (`/models`)

Place a CTranslate2 Faster-Whisper model directory (containing `model.bin`, `config.json`, `tokenizer.json`, etc.) inside `models/`:

```text
freefall-python/
└── models/
    └── faster-whisper-small/
        ├── config.json
        ├── model.bin
        ├── tokenizer.json
        └── vocabulary.txt
```

Verify offline discovery:

```powershell
python -m freefall stt list
python -m freefall stt check
```

## Configure BYOK OpenAI Endpoint & Proxy

Create `freefall.jsonc` in the project folder (see [`freefall.example.jsonc`](freefall.example.jsonc)) or run the interactive wizard:

```powershell
python -m freefall config init
```

Example `freefall.jsonc`:

```jsonc
{
  "base_url": "https://your-ai-server.example.com/v1",
  "model": "your-vision-model",
  "api_key_env": "FREEFALL_API_KEY",
  "proxy": {
    "http": "http://user:pass@proxy.company.com:8080",
    "https": "http://user:pass@proxy.company.com:8080",
    "no_proxy": "127.0.0.1,localhost,::1"
  },
  "models_dir": "./models",
  "whisper_model": "auto",
  "decider": "local",
  "record_sessions": false
}
```

## Usage

```powershell
# Check system readiness, local Faster-Whisper models, and BYOK/proxy config
python -m freefall doctor

# Dry run (default — plans actions without moving mouse or typing)
python -m freefall run --text "scroll down"
python -m freefall run --text "open Notepad and type hello"

# Live execution on Windows (Esc twice within 1 second stops everything)
python -m freefall run --live --text "search for quarterly report"

# Voice control via local WinMM mic + Faster-Whisper in /models
python -m freefall run --voice --live

# Private mode (captures only one target app's windows)
python -m freefall run --target-app Notepad --text "type hello"

# Launch pure-Python tkinter desktop Control Panel
python -m freefall gui

# Start pure-stdlib MCP server over stdio
python -m freefall mcp
```

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
