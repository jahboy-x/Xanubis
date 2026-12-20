# 🎬 XANUBIS — live translation + video dubbing (cloned voices)

STORM-LX plugin that starts the **Xanubis** portal (live translation and
multi-voice video dubbing, 100% local) and opens it in Firefox.

## Launch

**From the core main menu.** The plugin declares its entry in `plugin.json`
(`menu` field): it appears in the main menu after the other plugins (**🎬 Xanubis
— traduction live + doublage vidéo**). Selecting it loads the plugin, starts the
portal if it is not already running, and Firefox opens on
<http://127.0.0.1:8765>.

**The URL stays displayed**: the launcher writes it to the terminal (and the core
reads it back from `URL_ACCES.txt` to print it in its own terminal), so you can
open it in any other browser (Chrome, Edge…) or on the phone.

**On the phone**:

- **Same Wi-Fi**: the portal listens on the local network (`portal_host`
  = `0.0.0.0` in `config.json`; set `127.0.0.1` to restrict it to this computer).
  The launcher prints the phone address, such as `http://192.168.x.x:8765/`: open
  it in Chrome on the phone connected to the same Wi-Fi. If the phone does not
  answer, allow Python through the Windows firewall (private network).
- **Mobile data (4G/5G), anywhere**: at startup the plugin starts a Cloudflare
  tunnel (`cloudflared`, downloaded once into the plugin folder, ~56 MB) to the
  portal. It prints the public https address, such as
  `https://xxxx.trycloudflare.com/`: open it in Chrome on the phone, it works on
  Wi-Fi as well as on 4G/5G. The address changes at every plugin launch. The
  tunnel stops when the plugin stops (or when the core unloads it). `QTL_TUNNEL=0`
  disables the tunnel.

  ⚠️ With the tunnel, anyone who has the address can open the portal (the address
  is random, but public): do not share it.

**By hand**, if you prefer:

```bash
python plugin/live_translate/launcher.py
```

The launcher looks for the Xanubis application in the folder next to the plugin
folder (`QwenTwitchLive`, historical folder name), in a `Xanubis` folder, or at
the repository root (when the plugin is in `plugin/live_translate/`).

Useful variables:

| variable | role |
|---|---|
| `QTL_HOME` | application folder (otherwise automatic detection) |
| `QTL_HOST` | portal listen address (`0.0.0.0` local network, `127.0.0.1` this computer only) |
| `QTL_NO_BROWSER=1` | do not open Firefox |
| `QTL_FIREFOX` | path to `firefox.exe` if Firefox is not in the standard path |
| `QTL_TUNNEL=0` | do not open the Cloudflare tunnel (no mobile-data access) |

The portal is already running (same single instance)? The plugin reuses it
instead of trying to start a second one. If it started the portal itself, it
stops it when the core unloads the plugin (`shutdown`); otherwise it leaves it
running.

### What the plugin tells the core

| message received | effect |
|---|---|
| `{"event": "menu_action", "action": "open"}` | opens the portal in Firefox |
| `{"event": "shutdown"}` | stops the portal if started by the plugin, then exits |
| `{"event": "status"}` | returns the portal state and the running dubbing state |
| `{"event": "tool_call", "name": "live_translate_status"}` | state of the last dubbing (job, progress, voices, lines) |
| `{"event": "tool_call", "name": "live_translate_dub", "arguments": {"path": "…"}}` | starts dubbing a local file |
| `{"event": "tool_call", "name": "live_translate_dub", "arguments": {"url": "…"}}` | downloads (yt-dlp) then starts dubbing a URL |

It writes its address to `URL_ACCES.txt` (marker `URL A COLLER DANS CHROME`) and
logs the portal startup to `portail.log`.

## What the Xanubis portal does

- **Live translation**: listens to an audio output (Twitch, YouTube, game,
  meeting), transcribes, translates and speaks with a cloned voice (local
  Qwen3-TTS, or Qwen / Alibaba LiveTranslate if a DashScope key exists).
- **Multi-voice video dubbing**: imports a file, a local path or a URL (YouTube,
  Dailymotion, direct link…), detects speakers, clones each voice (speaker
  timbre, without the original accent), translates the lines, separates voice
  from ambience (Demucs) and remixes the original music/effects under the dub —
  for long videos, the original audio is kept under the dub with the original
  voices lowered during lines. French and original subtitles are embedded in the
  MP4 and available in the player (transcript, themes, speed, PiP, fullscreen).
- **Fully local**: Whisper large-v3, Index-Translate-2B, Qwen3-TTS — no paid API
  key.

## Files

| file | role |
|---|---|
| `plugin.json` | manifest read by the core (menu + agent tools) |
| `launcher.py` | launcher: starts/reuses the portal, opens Firefox, JSONL protocol |
| `URL_ACCES.txt` | portal address, read by the core (generated) |
| `portail.log` | portal output when started by the plugin (generated) |
| `cloudflared.exe` | Internet tunnel for the phone on 4G/5G (downloaded on first launch, not included) |
| `README.md` | this file |
