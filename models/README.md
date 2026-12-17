# Local Faster-Whisper Models (`/models`)

Freefall loads speech-to-text **100% offline** from this `models/` directory using
`faster-whisper` (`local_files_only=True`, with `HF_HUB_OFFLINE=1` and
`HF_HUB_DISABLE_TELEMETRY=1`). No model weights or telemetry ever leave your PC.

## Directory Layout

Place one or more CTranslate2 Faster-Whisper model folders inside `models/`:

```text
freefall-python/
└── models/
    ├── README.md
    ├── faster-whisper-small/
    │   ├── config.json
    │   ├── model.bin
    │   ├── tokenizer.json
    │   └── vocabulary.txt        (or vocabulary.json)
    └── faster-whisper-large-v3-turbo/
        ├── config.json
        ├── model.bin
        ├── preprocessor_config.json
        ├── tokenizer.json
        └── vocabulary.json
```

You can also place the model files (`model.bin`, `config.json`, etc.) directly inside
`models/` if you only keep a single model.

## How to Prepare Models on Another Machine (Offline Transfer)

If your Windows machine is air-gapped or behind a strict corporate proxy:

1. On a machine with internet access, download a CTranslate2 model from Hugging Face
   (for example `Systran/faster-whisper-small` or `mobiuslabsgmbh/faster-whisper-large-v3-turbo`)
   using `huggingface-cli download` or `git clone`:

   ```bash
   huggingface-cli download Systran/faster-whisper-small --local-dir faster-whisper-small
   ```

   Or convert any OpenAI Whisper checkpoint using `ct2-transformers-converter`.

2. Copy the resulting folder into `<project>/models/faster-whisper-small/`.
3. Verify it offline on Windows:

   ```powershell
   python -m freefall stt list
   python -m freefall stt check
   ```

4. Select a specific model folder in `freefall.jsonc` (`"whisper_model": "faster-whisper-small"`)
   or pass `--whisper-model faster-whisper-small` (default `"auto"` picks the first valid model found).
