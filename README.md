# 🎬 Xanubis

**Translate anything on your screen into French, and dub your videos with cloned voices. On Windows, 100% local, no API key.**

Xanubis listens to what plays on your PC — Twitch, YouTube, Netflix, Discord, Teams, a game — and translates it live into French, with the speaker's voice. It also dubs whole videos with one cloned voice per speaker, the original music and effects, and subtitles.

✅ **Free**: everything runs on your machine, nothing is sent to the Internet
✅ **Cloned voice**: clone a voice in 8 seconds, reused at every launch
✅ **Multi-voice dubbing**: import a video, a file or a link (YouTube, Dailymotion…)
✅ **Original ambience**: music and effects stay under the dub
✅ **Subtitles**: French and original tracks embedded in the MP4 file
✅ **Phone**: access over Wi-Fi or 4G/5G

### 🚀 Start Xanubis

1. Download the repository and unzip it, for example into `C:\Xanubis`
2. Double-click **`demarrer.bat`**
3. The interface opens in your browser: http://127.0.0.1:8765

### 📺 Demo

Watch `demo/demo_multivoix.mp4` to see a multi-voice dub.

**Who is it for?** Streamers who want to translate their live, and everyone who watches videos in another language.

*Questions or feedback? Open an Issue.*

### 📜 License

Xanubis is released under the **BSD Zero Clause License (0BSD)**. Anyone can use, copy, modify, share or sell it, for any purpose, with no condition. See `LICENSE`.

**Third-party models and tools keep their own licenses.** The Xanubis code is free, but not every component it uses is free in the same way. For example, OmniVoice has **CC-BY-NC** weights (non-commercial use only), and **Qwen3-TTS** also has its own license. If you sell Xanubis, check the license of each component first. This applies to the models and tools listed in section 13 (Components and references), such as Whisper, Index-Translate-2B, Argos Translate, Demucs, WeSpeaker, FFmpeg, Fish Audio, ElevenLabs and Alibaba LiveTranslate.

---


### Live translation and multi-voice video dubbing for Windows (100% local)

**Xanubis** translates in real time the sound of a video, a stream, a game or a
meeting (Twitch, YouTube, Netflix, Discord, Teams, etc.) into French with a
cloned voice, and **dubs entire videos** with several cloned voices, the
original ambience and subtitles.

Everything runs **locally**: a small web interface on `http://127.0.0.1:8765`,
no API key required, and no streaming software to install.

**Keywords:** Xanubis, live translation, AI dubbing, voice cloning, speech
translation, speech-to-text, text-to-speech, Windows, Twitch, YouTube,
Whisper, OmniVoice, Qwen3-TTS, local AI, open source.

```
Twitch / YouTube / game / meeting ──► Windows output ──► WASAPI loopback capture
                                              │ 16 kHz mono
                                              ▼
                        Whisper / Phonon ──► translation (Index-Translate-2B, Argos…)
                                              │ French text
                                              ▼
                        Qwen3-TTS (cloned voice) ──► headphones + FR / original subtitles
```

**Repository:** <https://github.com/jahboy-x/Xanubis> — **Author:** jahboy

---

## Table of contents

1. [What Xanubis can do](#1-what-xanubis-can-do)
2. [Live translation](#2-live-translation-twitch-youtube-games-meetings)
3. [Dubbing a video (multi-voice)](#3-dubbing-a-video-multi-voice)
4. [Phone (Wi-Fi and mobile data)](#4-phone-wi-fi-and-mobile-data)
5. [STORM-LX plugin and agent tools](#5-storm-lx-plugin-and-agent-tools)
6. [Requirements](#6-requirements)
7. [Installation](#7-installation)
8. [Usage](#8-usage)
9. [Costs](#9-costs)
10. [Troubleshooting](#10-troubleshooting)
11. [Repository layout](#11-repository-layout)
12. [Legal and ethics](#12-legal-and-ethics)
13. [Components and references](#13-components-and-references)

---

## 1. What Xanubis can do

| Feature | Details |
|---|---|
| **Live translation** | Listens to any Windows audio output, shows FR (+ original) subtitles, speaks with the streamer's cloned voice. |
| **Voice memory** | Type the streamer's name: their voice is cloned automatically (8 s captured) and reused at every launch. |
| **Multi-voice video dubbing** | Import a video, an audio file, a local path or a **URL** (YouTube, Dailymotion, direct link…) and get a **French dub** with one clone per speaker. |
| **Original ambience** | Separates voice from music/effects (Demucs) and remixes the original ambience under the dub; on long videos, keeps the original audio under the dub with the original voices lowered during lines. |
| **Subtitles** | **French** and **original** subtitle tracks embedded in the MP4 file (`mov_text`, French as default) and shown in the built-in player, with clickable transcript. |
| **Built-in player** | Play/pause, ±10 s, volume, speed (0.75× to 2×), fullscreen, PiP, original/dub audio switch, download of the dub (MP4) and of the audio (WAV). |
| **4 translation engines** | Local free (default), Fish Audio, ElevenLabs, Qwen / Alibaba LiveTranslate. |
| **Phone** | Portal reachable over Wi-Fi on the local network, and over 4G/5G through a Cloudflare tunnel started by the STORM-LX plugin. |
| **STORM-LX plugin** | Menu entry in the core, agent tools `live_translate_status` and `live_translate_dub`. |
| **Customisation** | 9 themes (Night, Midnight, Light, Sand, Neon, Ocean, Forest, Sakura, High contrast) and 3 display densities (Comfortable, Compact, Large text). |
| **Fully local** | Whisper large-v3, Index-Translate-2B, Qwen3-TTS or OmniVoice: no API key, no data sent to the Internet (except model downloads and URL import). |

---

## 2. Live translation (Twitch, YouTube, games, meetings)

The software translates **any sound played on the selected Windows output**:
no extension, no link to paste.

* **Videos and streaming**: YouTube, Twitch, Kick, Netflix, Prime Video, Disney+,
  Crunchyroll, TV replays, podcasts, radio, recorded conferences.
* **Video games**: single-player campaigns in a foreign language, online games
  with foreign teammates, MMO, RPG, visual novels…
* **Work and study**: Teams / Zoom / Meet / Webex meetings, webinars, online
  courses and MOOCs, tutorials, international meetings, interviews.
* **Communities**: Discord (voice channels, shared streams), WhatsApp / Signal /
  Telegram calls on PC, in-game voice chat, group listening.
* **Accessibility and learning**: French subtitles for the hard of hearing,
  help understanding an accent, bilingual reading, language learning.

### Engines

| Engine | Speech recognition | Translation | Voice | Key |
|---|---|---|---|---|
| **Local — free, no key** (default) | Phonon (fast, English) or Whisper (multilingual) | Local Index-Translate-2B, offline Argos or online deep-translator | Local OmniVoice, Qwen3-TTS, XTTS v2 or Windows voice (SAPI) | none |
| **Fish Audio** | Fish real-time ASR (WebSocket) | Argos or deep-translator | Fish synthesis with the cloned voice (`reference_id`) | `FISH_API_KEY` |
| **ElevenLabs** | — | — | real-time translation with cloned voice | `ELEVENLABS_API_KEY` (enterprise plans only) |
| **Qwen / Alibaba LiveTranslate** | DashScope WebSocket (built-in cloning) | — | real-time cloned voice | `DASHSCOPE_API_KEY` (Singapore region) |

> **Note (live streaming):** for direct streaming translation, leave the
> configuration as-is and keep **Phonon** as the speech recogniser (fast,
> English). Phonon is the default for live translation and should not be
> changed unless you need another language.

### Automatic voice memory

* **"Streamer / creator name"** field: type the name then click **Translate**. If
  the voice is already stored it is reused; otherwise 8 s of the stream are
  captured, transcribed and the voice is cloned automatically.
* During a session, change the name in the field: if the streamer is known the
  voice switches immediately; otherwise 10 s are listened to and their voice is
  cloned on the fly, without stopping the translation.
* **Stop** saves the typed name with the cloned voice (WAV sample in
  `enregistrements/` + entry in `config.json` → `voice_memory`), reused at the
  next launches.
* `auto_clone_streamer` setting (checked by default in Settings) to disable this
  automatic cloning.

### Useful options

* **Translate only the streamer's voice**: filters out sentences whose voice
  fingerprint (WeSpeaker) does not match the streamer — music and game dialogue
  are ignored (adjustable threshold, 0.40 by default).
* **Fixed words / phrases**: `Elden Ring = Elden Ring`, `speedrun = speedrun`
  (hotwords, Qwen / Alibaba engine).
* **Record the translation**: writes a `.wav` in `enregistrements/`.
* **Listen in the browser**: replays the last seconds of translation in the
  page, useful if the Windows output does not work.
* **Demo mode** (`--demo` or checkbox in Settings): test beeps, no API call, no
  tokens consumed.

### Avoiding echo (two audio outputs)

Loopback capture records **what the sound card plays**. If the translation comes
out on the same output as the video, it is heard again and translated again.

| Setup | Video plays on | Translation comes out on | Note |
|---|---|---|---|
| A (recommended) | Speakers / monitor | Headphones | Simplest, nothing to install. |
| B | Headphones | Monitor / speaker | Reverse, same principle. |
| C | A single output | Virtual cable (VB-Audio Cable) | If there is only one sound card; headphones listen to the cable. |

By default the program **refuses** to start if the source and the output are
identical. The *Allow identical output* checkbox overrides this (echo).

---

## 3. Dubbing a video (multi-voice)

The **"🎬 Doubler une vidéo (multi-voix, hors ligne)"** card turns a video or an
audio file into a **dubbed video**, with cloned voices, the original ambience,
subtitles and a built-in player. No API key is needed: everything runs on the
machine by default.

```
video / audio / URL (yt-dlp)
   │  ffmpeg → WAV 16 kHz mono
   ▼
Voice / ambience separation (Demucs, videos ≤ 8 min)
   │  beyond that: original audio kept under the dub (voices lowered during lines)
   ▼
Whisper large-v3 (VAD, batched on GPU): every line + detected language
   │
   ▼
Speaker diarisation (WeSpeaker voice fingerprints): 1 to 8 distinct speakers
   │  clean sample + reference text per speaker
   ▼
Translation of every line (Index-Translate-2B / Argos / chosen provider)
   │  into the language selected in "Langue de traduction"
   ▼
Cloning of EACH voice (local Qwen3-TTS) then synthesis of each line
with its speaker's voice (timing + speed adjustment)
   │
   ▼
Dub + original ambience mix → dub.wav
   ▼
MP4 mux: original video + dub AAC + French and original subtitles (mov_text)
   ▼
Built-in player: play/pause, ±10 s, volume, speed, fullscreen, PiP,
French / original subtitles, transcript, original ↔ dub audio switch, downloads
```

### Accepted inputs

* **Video / audio to dub**: file picker (`mp4, mkv, webm, mov, avi, ts, mp3,
  wav, m4a, flac…`).
* **Or a video URL**: YouTube, Dailymotion, direct link… (requires `yt-dlp`, see
  [Installation](#7-installation)).
* **A file already on disk**: local path, without re-import.

### Card settings

* **Translation language (dub)**: `fr`, `en`, `es`, `de`, `it`, `pt`, `nl`, `ja`,
  `ko`, `zh`, `ar`, `ru` (the source language is detected automatically and
  shown in the log).
* **Voice cloning**:
  * `Auto — cloner chaque voix de la vidéo`: each distinct speaker is cloned
    separately and speaks with **their own voice** in the dub;
  * an already cloned voice (list from `/api/voices`, filled by the voice
    memory): **all** lines are spoken with that single voice.
* **Dubbing engine**:
  * `auto`: **Qwen / Alibaba LiveTranslate** (DashScope) if a valid API key is
    present, otherwise the local engine (OmniVoice if *Settings → Sortie voix*
    is set to OmniVoice, otherwise Qwen3-TTS);
  * `local`: local engine according to *Settings → Voix de sortie* (Qwen3-TTS
    or OmniVoice);
  * `omnivoice`: local OmniVoice only (no key, no Qwen server);
  * `zen`: **Zen Translator pipeline (adapted local version)** — same 4-stage
    architecture as `zenlm/zen-translator` (ASR → translation → voice cloning →
    lip-sync) built from Xanubis' local engines: Whisper large-v3, local
    translation (Index-Translate-2B / Argos / configured provider), OmniVoice
    (or Qwen3-TTS when *Voix de sortie* is Qwen3-TTS) and MuseTalk lip-sync
    enabled automatically for videos. The official Zen Translator repository
    is an experimental prototype with no usable translation weights published
    and requires Qwen3-Omni-30B (~60 GB) + CosyVoice (no French support), so it
    cannot run as-is on an 8 GB GPU; this adapted pipeline runs fully locally
    with the hardware already supported. See *Zen Translator pipeline* below.
  * `qwen_live`: Qwen / Alibaba LiveTranslate only (key required).
  If the cloud engine fails, the local pipeline takes over automatically (a
  warning is written to the log).

### Zen Translator pipeline (adapted local version)

`app/zen_translator.py` implements the local adaptation of
<https://huggingface.co/zenlm/zen-translator>. The original project is a
prototype: the README says no usable model weights are published, its GitHub
repository is unavailable (404), and its stack (Qwen3-Omni-30B-A3B ≈ 60 GB,
CosyVoice 2.0 without French support, Wav2Lip) does not fit an 8 GB GPU.
Xanubis therefore keeps the **same four stages** with working local engines:

| Zen stage | Original (not runnable here) | Xanubis local adaptation |
|---|---|---|
| Speech recognition | Qwen3-Omni-30B audio encoder | faster-whisper large-v3 (batched CUDA) |
| Translation | Qwen3-Omni-30B / Hanzo API | local Index-Translate-2B, Argos or configured provider |
| Voice cloning | CosyVoice 2.0 (no French) | OmniVoice (default when installed) or Qwen3-TTS |
| Lip-sync | Wav2Lip | MuseTalk 1.5 (optional install in `vendor/MuseTalk`) |

To use it: choose **Pipeline Zen Translator (adapté local)** as the dubbing
engine in the video dubbing panel and run the dubbing. The voice engine
follows *Settings → Voix de sortie* (`auto` picks OmniVoice when installed,
otherwise Qwen3-TTS); lip-sync is turned on automatically for videos and is
skipped with a log message when MuseTalk is not installed. `/api/settings`
exposes the status of each stage under `zen_pipeline`.

> **Note (video translation):** for video dubbing, use **Whisper** with its
> largest model (**large-v3**). Set `dub_asr_model` to `large-v3` (or leave it
> on `auto`, which picks `large-v3` when it is already cached). This gives the
> best transcription quality for the dub.

### Voice cloning quality (Qwen3-TTS and OmniVoice)

* **Qwen3-TTS default (`auto`)**: full clone **ICL** (timbre + intonation) using
  the reference audio and its transcript, for live translation as well as
  dubbing. If no reference text is available, the server automatically falls
  back to the speaker fingerprint alone. `speaker_only` is still available in
  Settings → *Qwen3-TTS voice similarity*, but it gives a flatter, more robotic
  voice; `full` is an alias of `auto`.
* **OmniVoice** (`k2-fsa/OmniVoice`, Apache-2.0 code / CC-BY-NC weights): free,
  local, zero-shot voice cloning from a few seconds of reference audio + text,
  synthesising directly in French (or 600+ other languages). Select
  *Settings → Voix de sortie → OmniVoice* for live translation, or choose
  `OmniVoice local` as the dubbing engine. It needs no Qwen server and does not
  run at the same time as Qwen3-TTS on an 8 GB GPU (stop the Qwen server first,
  or select OmniVoice and restart the portal). *Étapes de génération OmniVoice*:
  16 (fast live), 24 (recommended) or 32 (best quality for dubbing).
* To keep the voice lively (less robotic): GPU runs use the **1.7B** Qwen3-TTS
  model by default (0.6B stays available in Settings → *Qwen3-TTS voice quality*),
  synthesis uses the recommended sampling (temperature 0.9, top-p 0.95, top-k 50,
  repetition penalty 1.05), each line gets a final punctuation mark, and speed-up
  is capped at 1.20× in dubbing / 1.08× live (a line that still runs long moves
  the next start slightly instead of overlapping it).

### Original ambience (music, sound effects, ambience)

* **Videos up to 8 minutes**: Demucs (`htdemucs`) separates the voice from the
  backing track; the original music and effects are remixed under the dub
  (normal level between lines, lowered while the dub speaks).
* **Videos longer than 8 minutes** (movies…): separation is skipped to save
  time. **The original audio is kept under the dub**: music, sound effects and
  ambience remain audible at all times, and the original voices are lowered
  during the French lines. A warning reminds you of this in the job log.
* If Demucs is not installed or fails, the same fallback applies: the video is
  never mute.

### Subtitles and player

* `dubbed_fr.vtt` (dub) and `source.vtt` (original) are written in the job folder
  **and embedded in the MP4 file**: `mov_text` subtitle tracks, the French track
  (`fra`, "VF") being the default one.
* In the built-in player, the **Sous-titres VF** checkbox (checked by default)
  shows the French track; **Sous-titres originaux** adds the original one.
* In VLC / MPV: Subtitles menu → the "VF" (French) track.
* The **transcript** (below the player) lists each line with its time, speaker,
  French text and original text; clicking a line seeks the playback.

### Progress and files

Processing runs in the background (the tab can stay open): progress bar, checked
steps, cloned-voice badges, warnings, log. When finished, the player opens
automatically; it is found again after a page reload through `job.json`. The
**Annuler le doublage** button interrupts a running job.

In `enregistrements/doublages/<job>/`:

| file | content |
|---|---|
| `dubbed.mp4` (or `.webm`) | original video + dub + French/original subtitles |
| `dub.wav` | full dub (voices + original ambience) |
| `dubbed_fr.vtt` / `source.vtt` | French / original subtitles |
| `voix_s1.wav`, … | speaker reference samples |
| `source_16k.wav` | extracted audio (16 kHz mono) |
| `job.json` | state, lines, voices, log |

### Known limits

* **Labial (lip-sync) is experimental**: the optional "Synchronisation labiale
  (lip-sync)" checkbox uses MuseTalk 1.5 to redraw the mouth to match the
  French audio. It requires MuseTalk and its weights in `vendor/MuseTalk`
  (not shipped). If MuseTalk is missing or fails, the dubbed video is kept
  unchanged (no lip-sync). Results vary by video and are not guaranteed.
* Segments come from Whisper: good overall sync, not to the hundredth of a
  second; overlapping lines are not separated (distinct voices are grouped by
  speaker, up to 8).
* Beyond 8 minutes, fine voice/ambience separation (Demucs) is not done: the
  original voices remain slightly audible under the dub during lines.
* Videos with exotic codecs are re-encoded to H.264/AAC for browser playback.

---

## 4. Phone (Wi-Fi and mobile data)

* **Same Wi-Fi**: the portal listens on the local network (`portal_host` =
  `0.0.0.0` in `config.json`, overridden by `QTL_HOST`). At startup the terminal
  prints `Telephone (meme Wi-Fi) : http://192.168.x.x:8765/`. Open that address
  in Chrome on the phone connected to the same Wi-Fi. If the phone does not
  answer, allow Python through the Windows firewall (private network).
* **Mobile data (4G/5G), anywhere**: the STORM-LX plugin starts a Cloudflare
  tunnel (`cloudflared`, downloaded once into the plugin folder) to the portal
  and shows an https address such as `https://xxxx.trycloudflare.com/`. It
  changes at every launch. `QTL_TUNNEL=0` disables the tunnel.

The addresses are also written to `plugin/live_translate/URL_ACCES.txt` (marker
`URL A COLLER DANS CHROME`): computer, Wi-Fi phone, mobile-data phone.

⚠️ With the tunnel, anyone who has the address can open the portal (the address
is random, but public): do not share it.

---

## 5. STORM-LX plugin and agent tools

The `plugin/live_translate/` folder is a **STORM-LX** plugin (see its
[README](plugin/live_translate/README.md)):

* menu entry **🎬 Xanubis — traduction live + doublage vidéo**: starts the portal
  if it is not already running and opens it in Firefox;
* reuses an already running portal (single instance);
* agent tools as JSONL on stdin/stdout: `live_translate_status` (dubbing status)
  and `live_translate_dub` (`path` or `url`, `target_language`, `voice`,
  `engine`);
* variables: `QTL_HOME` (application folder), `QTL_HOST`, `QTL_TUNNEL=0`,
  `QTL_NO_BROWSER=1`, `QTL_FIREFOX`.

---

## 6. Requirements

* Windows 10/11, **Python 3.10+** (tested on 3.12).
* **ffmpeg** and **ffprobe** in the `PATH` (`winget install Gyan.FFmpeg`).
* Firefox, Chrome or Edge (or any application that plays sound), and headphones
  **or** a second audio output for live translation.
* Optional: **NVIDIA GPU** (Whisper large-v3 on CUDA, Qwen3-TTS on GPU) — also
  works on the CPU, more slowly.
* 16 GB of RAM recommended for movies; several GB of disk space for the models
  (Whisper, Demucs, Qwen3-TTS, Index-Translate).
* Internet on first launch (model downloads); API keys are optional (cloud
  engines only).

---

## 7. Installation

### Quick start

1. Download / unzip this repository, for example into `C:\Xanubis`.
2. Double-click **`demarrer.bat`**.
   On first launch, `installer.ps1` creates `.venv`, installs the dependencies,
   copies `.env.example` to `.env`.
3. The interface opens in the browser: <http://127.0.0.1:8765>.

### Manual

```powershell
cd C:\Xanubis
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
.\.venv\Scripts\python.exe main.py
```

Options: `main.py --no-browser`, `main.py --demo` (beeps, no API call).

### Local building blocks for live and dubbing (once)

```powershell
.\.venv\Scripts\python.exe -m pip install faster-whisper ctranslate2 ^
    soundfile scipy demucs argostranslate deep-translator yt-dlp ^
    "realtimetts[qwen-server]" speakeronnx onnxruntime ^
    fermion-research safetensors zstandard
```

For **OmniVoice** voice cloning (optional, free), add:

```powershell
.\.venv\Scripts\python.exe -m pip install torchaudio omnivoice
```

| component | role |
|---|---|
| `faster-whisper` (+ `ctranslate2`) | Whisper speech recognition (live multilingual + large-v3 dubbing) |
| `fermion-research` | Phonon speech recognition (fast, English) for live |
| `argostranslate` | offline translation (recommended) |
| `deep-translator` | online translation without a key (fallback) |
| `demucs` | voice / ambience separation (music, effects) |
| `yt-dlp` | video downloads from a URL (YouTube, Dailymotion…) |
| `realtimetts[qwen-server]` | local Qwen3-TTS server (voice cloning + synthesis) |
| `torchaudio`, `omnivoice` | local OmniVoice zero-shot voice cloning (alternative to Qwen3-TTS) |
| `speakeronnx`, `onnxruntime` | WeSpeaker voice fingerprints (diarisation, voice filter) |
| `soundfile`, `scipy` | audio reading/writing, resampling |

NVIDIA GPU for Whisper: add the CUDA libraries:

```powershell
.\.venv\Scripts\python.exe -m pip install nvidia-cublas-cu12 nvidia-cuda-runtime-cu12 nvidia-cuda-nvrtc-cu12
```

The program automatically adds `nvidia/*/bin` to the DLL search path and falls
back to the CPU if CUDA is not available.

### Local Index-Translate-2B translation (no key)

Place:

* `llama-server.exe` (Windows build of llama.cpp) in `outils/llama/`;
* `Index-Translate-2B.Q4_K_M.gguf` in `modeles/`.

The portal starts the server automatically (`http://127.0.0.1:18085`) if it is
not already running; otherwise translation uses Argos, deep-translator or an API
provider.

### Local Qwen3-TTS server

Installed by `realtimetts[qwen-server]`: the portal starts
`realtimetts-qwen-server --device gpu --clone-mode auto --port 18084`
automatically at launch. On GPU it loads the **1.7B Base** model (most natural,
≈2.4 GB, downloaded on first use); on CPU it uses the **0.6B Base** model
(≈1.3 GB). Settings → *Qualité de la voix (Qwen3-TTS)*: `auto`, `1.7B` or
`0.6B`; changing the setting restarts the local server. Cloned voices are
created on demand (8 s of speech) and deleted after dubbing. Without this
server, live translation uses the Windows voice.

### Local OmniVoice cloning (alternative, no server)

Install with `.\.venv\Scripts\python.exe -m pip install torchaudio omnivoice`
(or `installer.ps1 -OmniVoice`). Select *Settings → Voix de sortie → OmniVoice*
for live translation and/or `OmniVoice local` as the dubbing engine. The model
`k2-fsa/OmniVoice` (~2.4 GB) downloads on first use. It uses the same 8 s voice
sample as Qwen3-TTS but needs no Qwen server. On an 8 GB GPU, do not run
OmniVoice and the Qwen3-TTS server at the same time: selecting OmniVoice stops
the portal-started Qwen server and prevents it from auto-starting.

### API keys (optional, cloud engines)

* **Qwen / Alibaba LiveTranslate**: Model Studio console
  <https://modelstudio.console.alibabacloud.com/> (**Singapore** region),
  *API-KEY* → *Create API key* (`sk-...`). Paste the key in **Réglages →
  Qwen / Alibaba → Clé API** (`DASHSCOPE_API_KEY` in `.env`).
* **Fish Audio**: <https://fish.audio/app/api-keys> (`FISH_API_KEY`), plus the
  *Voice ID* of the clone created on fish.audio.
* **ElevenLabs**: <https://elevenlabs.io/app/settings/api-keys>
  (`ELEVENLABS_API_KEY`), enterprise plans only for real-time translation.

Keys are stored locally only (`.env` and `config.json`), never shown again, and
never committed (`.gitignore`).

---

## 8. Usage

### Live translation

1. Open the stream in Firefox/Chrome/Edge and route its sound to the wanted output.
2. In the interface: **Écouter (source)** = the output where the browser plays;
   **Sortie de la voix traduite** = your headphones (different from the source).
3. Type the **streamer's name** (voice memory) then **▶ Traduire**.
   Subtitles scroll; tick *Afficher l'original* for the original language.
4. **■ Arrêter** finishes the last sentence cleanly and saves the voice.

### Dubbing a video

1. Choose a file, a URL or a local path.
2. Choose the **translation language**, the **voice cloning** mode and the **engine**.
3. Click **🎬 Doubler cette vidéo**. Follow the progress and the log.
4. At the end, the player opens: watch the dub with subtitles, compare with
   **Audio original**, download the dub (`⬇ Télécharger la VF`) or the audio
   (`⬇ Audio VF (.wav)`).

### Phone

Open in Chrome the Wi-Fi address (or the https tunnel address for mobile data)
shown in the terminal and in `URL_ACCES.txt`.

---

## 9. Costs

* **Local engine, local dubbing**: free. Only model downloads use the Internet.
* **Qwen / Alibaba LiveTranslate**: billed per token while the session is open
  (input audio ≈ 7 tokens/s, output audio ≈ 12.5 tokens/s; filtered silence is
  not billed): <https://www.alibabacloud.com/help/en/model-studio/model-pricing>.
* **Fish Audio**: usage-based billing (the `s3-pro-free` model is free).
* **ElevenLabs**: enterprise plans only for real-time translation.

---

## 10. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `401` / "Clé API refusée" (Qwen / Alibaba) | wrong, revoked key or wrong region | generate a new key in the Singapore region, or keep the `local` engine (dubbing falls back to local Qwen3-TTS by itself). |
| Dubbed video without music or sound effects | old version / missing original audio | update: the original audio is kept under the dub (long videos) or remixed after Demucs (≤ 8 min). Check the log and the job warning. |
| French subtitles not visible in the downloaded file | player hiding embedded tracks | the MP4 contains the `mov_text` tracks French (`fra`, default) and Original; in VLC/MPV pick the "VF" track. In the interface, the *Sous-titres VF* checkbox shows the VTT track. |
| English accent in the dub | old job (clone built with an English reference) | run the dubbing again: synthesis uses the speaker fingerprint only (`speaker_only`), without the source accent. |
| Robotic or flat voice in the dub | old job or Qwen `speaker_only` mode | keep *Qwen3-TTS voice similarity* on `auto` (full ICL clone), use the 1.7B model (`auto` on GPU), or select **OmniVoice** as *Voix de sortie* / dubbing engine, then run the dubbing again. |
| OmniVoice "mémoire GPU insuffisante" | Qwen3-TTS server still running on an 8 GB GPU | select OmniVoice in *Voix de sortie* (the portal stops its Qwen server), stop any manually started `realtimetts-qwen-server`, then restart the portal; or choose CPU. |
| Zen pipeline runs without lip-sync | MuseTalk not installed | install MuseTalk 1.5 and its weights in `vendor/MuseTalk` (the dubbed video is still produced without lip-sync; check the log). |
| Dubbing a movie is very slow | Demucs on CPU, Whisper on CPU | separation is skipped beyond 8 min; Whisper large-v3 is batched on CUDA GPU. |
| `Aucun périphérique` | no active audio output | plug in headphones or an output, restart. |
| Subtitles but no sound (live) | wrong output selected | pick another device, or *Écoute dans le navigateur*. |
| Silence captured / level 0 | the application plays on another output | pick the right source / output device in the app, then restart. |
| Clicks / hum | paused tab, capture loop | keep the tab active, change the output. |
| `Qwen / Alibaba LiveTranslate indisponible`, "Aucune voix n'a pu être clonée" | Qwen3-TTS server stopped | check `enregistrements/qwen_server.log`; check `realtimetts-qwen-server.exe` in `.venv\Scripts`. |
| `yt-dlp n'est pas installé` | URL without yt-dlp | `.\.venv\Scripts\python.exe -m pip install yt-dlp` (or `winget install yt-dlp`). |
| YouTube download `403` | blocked formats | Xanubis retries several formats and cookies (Firefox/Chrome/Edge); otherwise give a local file. |
| Phone cannot open the Wi-Fi address | Windows firewall | allow Python on the private network. |

---

## 11. Repository layout

```
main.py                    entry point (--demo, --no-browser)
demarrer.bat               double-click launcher
installer.ps1              venv + dependencies + audio self-test
requirements.txt           base dependencies
.env.example               API key template
app/
  server.py                local interface (HTTP + SSE), /api/dub/* routes
  engine.py                capture -> engine -> playback orchestration
  local.py                 free local engine (Whisper/Phonon + translation + voice)
  omnivoice_tts.py         local OmniVoice zero-shot voice cloning wrapper
  zen_translator.py        adapted Zen Translator pipeline (ASR + translation + clone + MuseTalk)
  local_mt.py              local Index-Translate-2B translation server (llama-server)
  dub.py                   video dubbing (ASR, diarisation, translation, clones, mix, mux)
  qwen.py                  Qwen / Alibaba LiveTranslate WebSocket client
  fish.py                  Fish engine (real-time ASR + local translation + TTS)
  elevenlabs.py            ElevenLabs Realtime Translation WebSocket client
  translate.py             translation (Index-Translate, Argos, deep-translator, API)
  voiceprint.py            WeSpeaker voice fingerprints (filter + diarisation)
  dsp.py                   resampling, PCM16, anti-click
  devices.py               WASAPI enumeration (loopback / outputs / microphones)
  config.py                .env + config.json (secrets are never sent back to the UI)
  fake_qwen.py             demo mode (beeps, 0 token)
  web/                     local page (HTML/CSS/JS, no external dependency)
plugin/live_translate/     STORM-LX plugin (menu, Cloudflare tunnel, agent tools)
demo/demo_multivoix.mp4    multi-voice dubbing sample
```

Not versioned (created at installation or during use): `.venv/`, `modeles/`,
`outils/`, `enregistrements/`, `config.json`, `.env`, log files.

---

## 12. Legal and ethics

* Translating a stream or a video for personal use is one thing; **rebroadcasting**
  the translation (cloned voice included) is another: you need the author's or
  the streamer's permission and must respect the platform's terms.
* Voice cloning is regulated: consent of the person being imitated, AI
  disclosures according to the platform. Do not publicly broadcast a cloned
  voice without permission.
* URL import (`yt-dlp`) must respect copyright and the terms of the sites; live
  translation only listens again to a local audio output.
* The terms of use of third-party models and services (Alibaba, Fish Audio,
  ElevenLabs, etc.) apply to their respective engines.

---

## 13. Components and references

* **Whisper / faster-whisper** (CTranslate2) — multilingual speech recognition.
* **Phonon / fermion-research** — fast English speech recognition.
* **Index-Translate-2B** via **llama.cpp** — offline local translation.
* **Argos Translate**, **deep-translator** — local / online translation.
* **Demucs** (`htdemucs`) — voice / music separation.
* **WeSpeaker** (`speakeronnx`) — voice fingerprints.
* **Qwen3-TTS** (`realtimetts-qwen-server`, `qwentts.cpp`) — voice cloning and synthesis.
* **OmniVoice** (`k2-fsa/OmniVoice`) — zero-shot multilingual voice cloning and synthesis (Apache-2.0 code, CC-BY-NC weights).
* **FFmpeg** — extraction, muxing, subtitles.
* **SoundCard / WASAPI** — Windows loopback capture.
* **Qwen / Alibaba LiveTranslate** — <https://www.alibabacloud.com/help/en/model-studio/qwen3-5-livetranslate-flash-realtime>
* **Cloudflare Tunnel** (`cloudflared`) — phone access over 4G/5G.
