# Trustik

A Chrome extension for checking factual claims in the active TikTok feed.

## Start the v0.4 backend on Windows

Run `.\Start-TikTrust.ps1 -Install -Check` from this directory to install the configured dependencies into the backend's ignored `.venv` and verify effective settings without contacting providers. Then run `.\Start-TikTrust.ps1` to bind the v0.4 backend to `127.0.0.1:8000`. Use `-Port` for a different loopback port, and add `-Media` to `-Install` only if you use local OCR or ASR. The launcher loads `backend_v0.3.2/backend/.env` and the database migrates additively at backend startup.

In the extension dashboard, use **Diagnostics → Connect local backend** and **Refresh backend diagnostics**. If the backend requires a bearer token, enter it under **Analysis settings**. Keep provider keys in the backend environment.

Open **Backend settings** to tune the local startup profile. With bearer authentication disabled, copy the extension origin shown in that tab into `TIKTRUST_EXTENSION_ORIGIN` in the backend `.env` and restart once to authorize this extension. Workload presets and **Reset to recommended** fill a draft. **Save changes** updates the backend `.env` and takes effect on the next restart. Provider key fields accept replacements and show only whether a key is configured. Settings supplied by the operating system are locked in the dashboard.

With adaptive scheduling live, the extension keeps eligible work for the four videos
before the active video in each tab's feed. The active video gets first access to
available capacity. Set `backwardRetentionVideos` in the extension's stored
`settings` to change the window. A value of `0` disables backward retention.

## Local media extraction

From `backend_v0.3.2/backend`, install the media dependencies with
`python -m pip install -r requirements-media.txt`. Restart the loopback backend
after setting any environment overrides. Local media requests use the existing
`TIKTRUST_MEDIA_TOKEN` and `TIKTRUST_MEDIA_ORIGIN` settings on the backend and
`mediaUrl` and `mediaToken` in the extension's stored settings. Multimodal fallback
and visual enrichment are enabled by default. The `enableMultimodalFallback` and
`enableVisualEnrichment` settings can disable them individually. The origin is
`chrome-extension://<extension-id>`, and the shared token must be at least 24 characters.

- Speech uses `models/whisper-turbo-egy-int8` first and tries
  `models/faster-whisper-large-v3-turbo` if the first checkpoint cannot load.
  Set `TIKTRUST_WHISPER_MODEL` to an absolute checkpoint path to select one explicitly.
- Backend OCR tries Tesseract with Arabic and English data first and falls back
  to the local EasyOCR weights when Tesseract fails or returns no text. On Windows,
  the worker checks the standard Program Files install. Set `TIKTRUST_TESSERACT`
  to the executable path for a custom install.
- Set `TIKTRUST_MODELS_DIR` to an absolute path if the models folder is moved.
  The default is the workspace's `models` folder beside `Trustik-v0.4`.
