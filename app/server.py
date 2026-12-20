"""Interface locale (http://127.0.0.1:8765) : bouton Traduire / Arreter, sous-titres, reglages."""
from __future__ import annotations

import io
import json
import mimetypes
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import wave
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

import numpy as np

from . import config, devices, dub
from .engine import Engine, OUTPUT_RATE

WEB_DIR = Path(__file__).resolve().parent / "web"


def lan_ip() -> str:
    """Adresse IPv4 de cet ordinateur sur le reseau local (vide si aucune)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return ""


def _safe_print(text: str) -> None:
    """Ecrit sur la console sans planter si sa police/encodage ne connait pas un caractere."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, errors="replace").decode(enc, errors="replace"), flush=True)


class Hub:
    """Etat partage + diffusion des evenements vers les clients (SSE)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.subscribers: list[queue.Queue] = []
        self.engine = Engine(self.emit)
        self.last = {"state": "idle", "caption": {"fr": "", "src": ""}, "usage": {}}

    def emit(self, kind: str, payload: dict) -> None:
        msg = json.dumps({"type": kind, **payload}, ensure_ascii=False)
        if kind == "error":
            _safe_print(f"[erreur] {payload.get('msg', '')}")
        elif kind == "log":
            _safe_print(f"[info] {payload.get('msg', '')}")
        with self.lock:
            if kind == "state":
                self.last["state"] = payload.get("state")
            if kind == "caption":
                self.last["caption"] = payload
            if kind == "usage":
                self.last["usage"] = payload
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)


HUB = Hub()
# les evenements du doublage de videos (progression, etapes, journal) passent par le SSE
dub.MANAGER.set_emitter(HUB.emit)

# jeton de changement de streamer : invalide un clonage automatique en cours
# si le nom change encore, si on arrete, ou si une nouvelle session demarre.
_switch_lock = threading.Lock()
_switch_token = 0
_switch_name = ""
# un seul telechargement depuis une URL a la fois
_url_dl_lock = threading.Lock()


# ----------------------------------------------- memoire des voix par streamer
def _norm_streamer(name) -> str:
    """Nom du streamer normalise (espaces multiples supprimes)."""
    return " ".join(str(name or "").split()).strip()


def _voice_name_for(streamer: str) -> str:
    """Nom de voix Qwen stable, derive du nom du streamer (a-z0-9_-)."""
    v = re.sub(r"[^a-z0-9]+", "_", _norm_streamer(streamer).lower()).strip("_")
    return v or "streamer"


def _clone_warning(capture: dict) -> str:
    """Avertissement si l'echantillon est trop faible, trop court ou sans parole claire."""
    if capture.get("weak"):
        return "Son tr\u00e8s faible : refais la capture quand le streamer parle fort."
    problems = []
    if capture.get("short"):
        problems.append(f"seulement {float(capture.get('speech_s') or 0.0):.1f} s de parole propre "
                        "(minimum conseill\u00e9 : 4 s)")
    plausible = capture.get("plausible")
    if plausible is None:
        plausible = bool(capture.get("ref_text"))
    if not plausible:
        heard = str(capture.get("heard_text") or capture.get("ref_text") or "").strip()
        detail = f" (\u00ab {heard} \u00bb reconnu)" if heard else ""
        problems.append("parole claire insuffisante" + detail + " : clone simplifi\u00e9")
    if not problems:
        return ""
    return " ; ".join(problems) + ". Refais la capture pendant que le streamer parle plus longtemps."


def _remember_streamer(streamer: str, voice: str = "", reference_wav: str = "",
                       source: str = "", ref_text: "str | None" = None) -> dict:
    """Associe un nom de streamer a sa voix clonee (memoire persistante dans config.json)."""
    display = _norm_streamer(streamer)
    if not display:
        return {}
    s = config.load_settings()
    mem = dict(s.get("voice_memory") or {})
    key = display.lower()
    entry = dict(mem.get(key) or {})
    entry["streamer"] = display
    entry["voice"] = voice or entry.get("voice") or _voice_name_for(display)
    ref = reference_wav or entry.get("reference_wav") or ""
    if ref:
        entry["reference_wav"] = str(ref)
    if source:
        entry["source"] = str(source)
    if ref_text is not None:
        clean = ref_text.strip()
        if clean:
            entry["ref_text"] = clean
            entry["icl"] = True
        else:
            entry.pop("ref_text", None)
            entry["icl"] = False
    entry["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    mem[key] = entry
    config.save_settings({"voice_memory": mem})
    return entry


# ------------------------------------------------- serveur Qwen3-TTS auto-demarre
_qwen_proc: "subprocess.Popen | None" = None
_qwen_lock = threading.Lock()


def _qwen_server_exe() -> "Path | None":
    """Executable du serveur Qwen3-TTS installe dans le meme environnement Python."""
    name = "realtimetts-qwen-server.exe" if os.name == "nt" else "realtimetts-qwen-server"
    for candidate in (Path(sys.executable).parent / name, Path(sys.executable).parent / "Scripts" / name):
        if candidate.exists():
            return candidate
    return None


def ensure_qwen_server(url: str, device: str = "auto", log=None, model: str = "auto") -> None:
    """Demarre le serveur Qwen3-TTS local s'il ne repond pas deja (sans bloquer l'UI)."""
    global _qwen_proc
    say = log or (lambda m: None)
    from .local import (DEFAULT_QWEN_URL, QWEN_MODEL_06B, QWEN_MODEL_17B,
                        qwen_health, qwen_model_id, qwen_running_model)

    url = (url or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
    wanted = qwen_model_id(model, device)
    if qwen_health(url):
        running = qwen_running_model(url)
        if not running or running == wanted:
            say("Serveur Qwen3-TTS deja actif : clonage vocal disponible.")
            return
        # Un autre modele tourne (changement de reglage) : on ne remplace que le
        # serveur demarre par ce portail.
        with _qwen_lock:
            ours = _qwen_proc is not None and _qwen_proc.poll() is None
        if not ours:
            say(f"Serveur Qwen3-TTS deja actif avec {running.split('/')[-1]} "
                f"(modele demande : {wanted.split('/')[-1]}) : relance le portail pour changer.")
            return
        say(f"Changement de modele Qwen3-TTS : {running.split('/')[-1]} -> {wanted.split('/')[-1]}...")
        stop_qwen_server()
        deadline = time.time() + 10.0
        while time.time() < deadline and qwen_health(url, timeout=0.6):
            time.sleep(0.3)
    with _qwen_lock:
        if _qwen_proc is not None and _qwen_proc.poll() is None:
            return  # un demarrage est deja en cours
        exe = _qwen_server_exe()
        if exe is None:
            say("Serveur Qwen3-TTS introuvable : pip install \"realtimetts[qwen-server]\" "
                "puis relance (sans lui, la voix sera celle de Windows).")
            return
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 18084
        dev = "cpu" if str(device).lower() == "cpu" else "gpu"
        # auto = clone complet ICL (timbre + intonation) quand la voix a son texte de reference
        clone_mode = "speaker_only" if dev == "cpu" else "auto"
        cmd = [str(exe), "--device", dev, "--clone-mode", clone_mode,
               "--host", host, "--port", str(port)]
        if wanted != QWEN_MODEL_06B:
            cmd += ["--model-id", wanted]
        size = "2,4 Go" if wanted == QWEN_MODEL_17B else "1,3 Go"
        say(f"Demarrage du serveur Qwen3-TTS ({wanted.split('/')[-1]}, telechargement {size} "
            "au 1er lancement, puis chargement ~30 s)...")
        try:
            log_dir = config.ROOT / "enregistrements"
            log_dir.mkdir(exist_ok=True)
            log_file = open(log_dir / "qwen_server.log", "ab", buffering=0)
            _qwen_proc = subprocess.Popen(
                cmd, cwd=str(config.ROOT), stdin=subprocess.DEVNULL,
                stdout=log_file, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as exc:
            say(f"Demarrage du serveur Qwen3-TTS impossible : {exc}")
            return
    threading.Thread(target=_await_qwen_ready, args=(url, say), daemon=True).start()


def _await_qwen_ready(url: str, say) -> None:
    from .local import qwen_health

    deadline = time.time() + 150
    while time.time() < deadline:
        if qwen_health(url, timeout=2.0):
            say("Serveur Qwen3-TTS pret : le clone de la voix du streamer est actif.")
            return
        if _qwen_proc is not None and _qwen_proc.poll() is not None:
            say("Le serveur Qwen3-TTS s'est arrete (voir enregistrements/qwen_server.log).")
            return
        time.sleep(2.0)
    say("Serveur Qwen3-TTS toujours en chargement (voir enregistrements/qwen_server.log).")


def stop_qwen_server() -> None:
    """Arrete le serveur Qwen3-TTS uniquement s'il a ete demarre par le portail."""
    global _qwen_proc
    proc, _qwen_proc = _qwen_proc, None
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            # taskkill /T tue aussi le processus Python lance par le lanceur .exe
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def make_handler():
    class Handler(BaseHTTPRequestHandler):
        server_version = "Xanubis/1.0"

        def log_message(self, fmt, *args):  # silencieux
            pass

        def handle_one_request(self):
            # un onglet ferme / un flux SSE interrompu ne doit pas polluer la console
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.close_connection = True

        # ------------------------------------------------------------ utils
        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: Path, ctype: str):
            if not path.exists():
                self._json({"error": "introuvable"}, 404)
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return {}

        # -------------------------------------------------------------- GET
        def do_GET(self):
            u = urlparse(self.path)
            p = u.path
            if p in ("/", "/index.html"):
                return self._file(WEB_DIR / "index.html", "text/html; charset=utf-8")
            if p == "/app.js":
                return self._file(WEB_DIR / "app.js", "application/javascript; charset=utf-8")
            if p == "/api/i18n":
                lang = (parse_qs(u.query).get("lang") or ["fr"])[0]
                lang = (lang or "fr").lower().split("-")[0]
                if lang == "fr":
                    return self._json({})
                fpath = WEB_DIR / "i18n" / (lang + ".json")
                if fpath.is_file():
                    try:
                        return self._json(json.loads(fpath.read_text(encoding="utf-8")))
                    except Exception:
                        return self._json({})
                return self._json({}, 404)
            if p == "/style.css":
                return self._file(WEB_DIR / "style.css", "text/css; charset=utf-8")
            if p == "/api/devices":
                return self._json(devices.devices_payload())
            if p == "/api/voices":
                return self._json(self._voices_payload())
            if p == "/api/settings":
                s = config.public_settings()
                s["state"] = HUB.last["state"]
                return self._json(s)
            if p == "/api/translate/models":
                prov = (parse_qs(u.query).get("provider") or [""])[0]
                try:
                    from . import translate
                    return self._json({"ok": True, "models": translate.list_models_for(prov)})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)[:200], "models": []})
            if p == "/api/status":
                eng = HUB.engine
                return self._json({
                    "state": eng.state,
                    "caption": HUB.last["caption"],
                    "usage": eng.stats.get("usage") or {},
                    "input_seconds": round(eng.stats.get("input_seconds", 0.0), 1),
                    "output_seconds": round(eng.stats.get("output_seconds", 0.0), 1),
                })
            if p == "/api/dub/status":
                return self._json(dub.MANAGER.status())
            if p == "/api/dub/media":
                return self._dub_media(parse_qs(u.query))
            if p == "/api/events":
                return self._sse()
            if p == "/audio.wav":
                return self._audio_tail(parse_qs(u.query))
            return self._json({"error": "not found"}, 404)

        def _send_media(self, path: Path, download: bool = False):
            """Sert un fichier media (video/audio/VTT) avec support HTTP Range."""
            if not path.is_file():
                return self._json({"error": "introuvable"}, 404)
            ctype = {
                ".vtt": "text/vtt; charset=utf-8",
                ".wav": "audio/wav",
                ".mp4": "video/mp4",
                ".m4v": "video/mp4",
                ".webm": "video/webm",
                ".mov": "video/quicktime",
                ".mkv": "video/x-matroska",
                ".mp3": "audio/mpeg",
                ".m4a": "audio/mp4",
                ".ogg": "audio/ogg",
                ".opus": "audio/ogg",
                ".flac": "audio/flac",
                ".aac": "audio/aac",
            }.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            size = path.stat().st_size
            rng = self.headers.get("Range")
            want_range = bool(rng)
            span = dub.parse_range(rng or "", size)
            if want_range and span is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = span if span is not None else (0, size - 1)
            length = max(0, end - start + 1)
            try:
                self.send_response(206 if span is not None else 200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if span is not None:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Cache-Control", "no-store")
                if download:
                    self.send_header("Content-Disposition",
                                     "attachment; filename*=UTF-8''" + quote(path.name))
                self.end_headers()
                if self.command == "HEAD":
                    return
                with open(path, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(256 * 1024, rem))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

        def _dub_media(self, qs):
            job_id = (qs.get("job") or [""])[0]
            kind = (qs.get("kind") or ["original"])[0]
            if kind not in ("original", "dubbed", "audio", "vtt_fr", "vtt_src", "dubbed_lipsync", "dubbed_plain"):
                return self._json({"error": "type inconnu"}, 400)
            path = dub.MANAGER.file_for(job_id, kind)
            if path is None:
                return self._json({"error": "média introuvable"}, 404)
            download = (qs.get("download") or [""])[0] in ("1", "true", "yes")
            return self._send_media(path, download=download)

        def _dub_upload(self, qs):
            """Recoit un fichier video/audio en flux brut (sans JSON/base64) puis lance le doublage."""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                n = 0
            if n <= 0:
                return self._json({"ok": False, "error": "Fichier vide ou taille inconnue."}, 400)
            if n > dub.MAX_UPLOAD_BYTES:
                return self._json({"ok": False, "error": "Fichier trop volumineux pour le doublage."}, 413)
            if dub.MANAGER.status().get("busy"):
                return self._json({"ok": False, "error":
                                   "Un doublage est déjà en cours : attends la fin ou annule-le."}, 409)
            name = (qs.get("name") or ["video.mp4"])[0]
            try:
                path, display = dub.new_upload_path(dub.MANAGER.root, name)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            part = path.with_name(path.name + ".part")
            remaining = n
            try:
                with open(part, "wb") as f:
                    while remaining > 0:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise RuntimeError("Téléversement interrompu.")
                        f.write(chunk)
                        remaining -= len(chunk)
                os.replace(part, path)
            except Exception as exc:
                try:
                    part.unlink()
                except OSError:
                    pass
                return self._json({"ok": False, "error": f"Import interrompu : {exc}"}, 400)
            options = {
                "name": display,
                "target_language": (qs.get("target_language") or [""])[0] or None,
                "voice": (qs.get("voice") or [""])[0] or None,
                "engine": (qs.get("engine") or [""])[0] or None,
            }
            try:
                job = dub.MANAGER.start(path, {k: v for k, v in options.items() if v is not None or k == "name"})
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)}, 500)
            return self._json({"ok": True, "job": job})

        def _dub_start(self, body):
            """Lance le doublage d'un fichier deja present sur le disque local."""
            raw = str(body.get("path") or "").strip().strip('"').strip("'")
            if not raw:
                return self._json({"ok": False, "error": "Indique le chemin d'une vidéo ou d'un audio."}, 400)
            try:
                p = Path(raw).expanduser()
                if not p.is_file():
                    return self._json({"ok": False, "error": f"Fichier introuvable : {raw}"}, 404)
                dub.safe_upload_name(p.name)
                options = {k: body.get(k) for k in ("name", "target_language", "voice", "engine")
                           if body.get(k) is not None}
                job = dub.MANAGER.start(p, options)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)}, 500)
            return self._json({"ok": True, "job": job})

        def _dub_url(self, body):
            """Telecharge une video depuis une URL (yt-dlp) puis lance le doublage."""
            url = str(body.get("url") or "").strip()
            if not dub.is_url(url):
                return self._json({"ok": False, "error": "Indique une URL http(s) valide "
                                   "(ex. https://www.youtube.com/watch?v=…)."}, 400)
            if dub.MANAGER.status().get("busy"):
                return self._json({"ok": False, "error":
                                   "Un doublage est déjà en cours : attends la fin ou annule-le."}, 409)
            if not dub.ytdlp_command():
                return self._json({"ok": False, "error": "yt-dlp n'est pas installé : "
                                   "impossible de télécharger depuis une URL."}, 400)
            if not _url_dl_lock.acquire(blocking=False):
                return self._json({"ok": False, "error":
                                   "Un téléchargement depuis une URL est déjà en cours."}, 409)
            try:
                path, title = dub.download_url(url, dub.MANAGER.root, None,
                                               lambda m: HUB.emit("log", {"msg": m}))
                options = {k: body.get(k) for k in ("target_language", "voice", "engine")
                           if body.get(k) is not None}
                options["name"] = title
                job = dub.MANAGER.start(path, options)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)}, 500)
            finally:
                _url_dl_lock.release()
            return self._json({"ok": True, "job": job})

        def _audio_tail(self, qs):
            try:
                secs = float(qs.get("seconds", ["5"])[0])
            except ValueError:
                secs = 5.0
            pcm = HUB.engine.ring.snapshot_pcm16()
            keep = int(OUTPUT_RATE * max(0.5, min(secs, 15))) * 2
            pcm = pcm[-keep:]
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(OUTPUT_RATE)
                w.writeframes(pcm)
            body = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _process_reference(self, mono, rate, url, voice, ref_path, register=True):
            """Nettoie un echantillon de voix, l'ecrit en WAV, le transcrit et
            l'enregistre cote Qwen3-TTS (si demande et si le serveur repond).

            Sert aussi bien a la capture directe qu'au buffer tournant (arret) ou
            a la capture en direct pendant un changement de streamer.
            """
            from .local import (MIN_REFERENCE_SPEECH_S, clean_reference_speech,
                                qwen_health, qwen_register_voice, transcribe_reference)

            out = Path(ref_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            mono = clean_reference_speech(np.asarray(mono, dtype=np.float32).reshape(-1), rate=rate)
            speech_s = len(mono) / float(rate) if mono.size else 0.0
            peak = float(np.max(np.abs(mono))) if mono.size else 0.0
            # une reference faible donne une voix clonee faible : on normalise a 0.8
            if peak > 1e-4:
                mono = np.clip(mono * (0.8 / peak), -1.0, 1.0)
            pcm = (np.clip(mono, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            with wave.open(str(out), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(pcm)
            # texte prononce dans l'echantillon (langue du streamer) : clone complet ICL
            HUB.emit("log", {"msg": f"Transcription de l'echantillon ({speech_s:.1f} s de parole) "
                                      "pour le clone de la voix..."})
            heard = transcribe_reference(str(out))
            words = len(heard.split())
            # une parole normale donne au moins ~0.6 mot par seconde
            plausible = bool(heard) and words >= max(2, int(speech_s * 0.6))
            result = {"path": str(out), "peak": peak, "voice": voice,
                      "ref_text": heard if plausible else "", "heard_text": heard,
                      "speech_s": round(speech_s, 1),
                      "short": speech_s < MIN_REFERENCE_SPEECH_S,
                      "weak": peak < 0.05, "plausible": plausible,
                      "registered": False}
            if register and qwen_health(url):
                try:
                    qwen_register_voice(url, voice, str(out), ref_text=result["ref_text"])
                    result["registered"] = True
                except Exception as exc:
                    HUB.emit("log", {"msg": f"Voix '{voice}' : enregistrement Qwen reporté ({exc})."})
            return result

        def _register_if_possible(self, url, voice, ref, ref_text=""):
            """Enregistre la voix aupres du serveur Qwen3-TTS s'il est actif."""
            from .local import qwen_health, qwen_register_voice

            if not qwen_health(url):
                return False
            try:
                qwen_register_voice(url, voice, ref, ref_text=ref_text or "")
                return True
            except Exception as exc:
                HUB.emit("log", {"msg": f"Voix '{voice}' : enregistrement Qwen reporté ({exc})."})
                return False

        def _capture_and_register(self, seconds, src, url, voice, ref_path=None, attempts=3):
            """Capture N secondes (loopback), nettoie, transcrit et enregistre la voix clonee.

            Si la capture contient trop peu de parole claire (bruit de jeu, musique) ou
            moins de 4 s de parole propre, elle est refaite automatiquement (jusqu'a
            `attempts` essais).
            """
            from . import engine as engine_mod

            out = Path(ref_path) if ref_path else (engine_mod.dsp_dir() / "voix_reference.wav")
            out.parent.mkdir(parents=True, exist_ok=True)
            result: dict = {}
            for attempt in range(1, max(1, int(attempts)) + 1):
                label = (f"Capture de la voix du streamer ({seconds:.0f} s) — laisse le streamer parler..."
                         if attempt == 1 else
                         f"Capture peu fiable : nouvelle tentative ({attempt}/{attempts})...")
                HUB.emit("log", {"msg": label})
                mono = engine_mod.capture_reference(seconds, src)
                result = self._process_reference(mono, engine_mod.CAPTURE_RATE, url, voice, out)
                result["seconds"] = seconds
                result["attempts"] = attempt
                if result["plausible"] and not result["short"] and not result["weak"]:
                    break
                if attempt < attempts:
                    if result["weak"]:
                        why = "son faible"
                    elif result["short"]:
                        why = f"{result['speech_s']:.1f} s de parole seulement"
                    else:
                        why = f"texte reconnu trop court (\u00ab {result.get('heard_text') or 'rien'} \u00bb)"
                    HUB.emit("log", {"msg": f"Capture peu fiable ({why}) : nouvelle tentative..."})
            return result

        def _resolve_streamer_voice(self, streamer, src, s):
            """Voix a utiliser pour ce streamer : (voix, echantillon, capture_faite).

            - voix deja connue du serveur Qwen -> reutilisee (aucune capture)
            - voix connue seulement en memoire (echantillon conserve) -> reenregistree
            - streamer inconnu -> 8 s du stream sont capturees et clonees
            Si le serveur Qwen3-TTS n'est pas encore pret, l'echantillon est quand
            meme capture et mis en memoire : le clone sera enregistre des que possible.
            """
            from .local import (DEFAULT_QWEN_URL, qwen_health, qwen_list_voices,
                                qwen_register_voice, transcribe_reference)

            url = str(s.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
            qwen_ok = qwen_health(url)
            voice = _voice_name_for(streamer)
            mem = dict(s.get("voice_memory") or {})
            entry = mem.get(_norm_streamer(streamer).lower()) or {}
            known = [str(v.get("name")) for v in qwen_list_voices(url)] if qwen_ok else []
            # pas de repli sur l'echantillon global : il appartient peut-etre a un autre
            # streamer et clonerait la mauvaise voix. Sans echantillon, on capture.
            ref = str(entry.get("reference_wav") or "").strip()
            ref_text = str(entry.get("ref_text") or "").strip()
            ref_ok = bool(ref and os.path.exists(ref))
            # l'echantillon a ete capture depuis un autre peripherique que la source
            # actuelle : la voix du streamer risque de ne pas etre reconnue.
            entry_src = str(entry.get("source") or "").strip()
            if entry_src and src and entry_src != src:
                HUB.emit("log", {"msg":
                    f"Attention : l'echantillon de voix de « {voice} » a ete capture depuis un "
                    "autre peripherique audio que la source actuelle. Si le streamer n'est pas "
                    "reconnu (sous-titres vides), refais une capture de sa voix."})
            if not qwen_ok:
                HUB.emit("log", {"msg": "Serveur Qwen3-TTS inactif : voix Windows en attendant. "
                                          "L'echantillon du streamer est tout de meme prepare pour le clone."})
            if voice in known:
                # voix deja sur le serveur : on verifie qu'elle utilise le clone complet
                # (avec texte de reference). Sinon on la re-enregistre depuis l'echantillon.
                if ref_ok and not (ref_text and entry.get("icl")):
                    if not ref_text:
                        ref_text = transcribe_reference(ref)
                    if ref_text:
                        try:
                            qwen_register_voice(url, voice, ref, ref_text=ref_text)
                            _remember_streamer(streamer, voice=voice, reference_wav=ref,
                                               source=src, ref_text=ref_text)
                            HUB.emit("log", {"msg": f"Voix '{voice}' mise a niveau : clone complet "
                                                      "(timbre + intonation)."})
                        except Exception as exc:
                            HUB.emit("log", {"msg": f"Mise a niveau du clone impossible ({exc}) : "
                                                      "voix existante reutilisee."})
                    else:
                        HUB.emit("log", {"msg": f"Voix '{voice}' : texte de reference introuvable, "
                                                  "clone simplifie conserve."})
                HUB.emit("log", {"msg": f"Voix clonee '{voice}' trouvee dans la memoire : reutilisee."})
                return voice, ref, False
            if ref_ok:
                if qwen_ok:
                    try:
                        if not ref_text:
                            ref_text = transcribe_reference(ref)
                        qwen_register_voice(url, voice, ref, ref_text=ref_text)
                        HUB.emit("log", {"msg": f"Voix '{voice}' reenregistree depuis la memoire (sans capture)."})
                    except Exception as exc:
                        HUB.emit("log", {"msg": f"Reenregistrement impossible ({exc}) : voix conservee pour plus tard."})
                else:
                    HUB.emit("log", {"msg": f"Voix '{voice}' trouvee dans la memoire : reutilisee (clone Qwen en attente)."})
                _remember_streamer(streamer, voice=voice, reference_wav=ref, source=src,
                                   ref_text=ref_text)
                return voice, ref, False
            if s.get("auto_clone_streamer") is False:
                HUB.emit("log", {"msg":
                    f"Clonage automatique désactivé : la voix de « {streamer} » n'est pas "
                    "capturée (voix précédente ou voix Windows utilisée)."})
                return "", "", False
            out = config.ROOT / "enregistrements" / f"voix_{voice}.wav"
            try:
                r = self._capture_and_register(8.0, src, url, voice, ref_path=str(out))
            except Exception as exc:
                HUB.emit("error", {"msg": f"Capture de la voix impossible : {exc}"})
                return "", "", False
            _remember_streamer(streamer, voice=voice, reference_wav=r["path"], source=src,
                               ref_text=r.get("ref_text") or "")
            msg = f"Nouvelle voix clonee '{voice}' ({r.get('speech_s', 0.0):.1f} s de parole, " \
                  f"pic {r['peak']:.3f}, " + (
                      "clone complet" if r.get("ref_text") else "clone simplifie") + ")."
            if not r.get("registered"):
                msg += " Enregistrement Qwen en attente (serveur inactif)."
            warn = _clone_warning(r)
            if warn:
                msg += " ATTENTION : " + warn
            HUB.emit("log", {"msg": msg})
            if r.get("ref_text"):
                HUB.emit("log", {"msg": f"Texte de reference ({r.get('speech_s', 0.0):.1f} s) : "
                                          f"\u00ab {r['ref_text']} \u00bb"})
            return voice, r["path"], True

        # ------------------------------------------ changement de streamer a chaud
        def _forget_auto_streamer(self, old_voice, new_voice, url, new_ref):
            """Retire l'entree auto 'streamer' creee au demarrage sans nom."""
            if not old_voice or old_voice == new_voice:
                return
            s = config.load_settings()
            mem = dict(s.get("voice_memory") or {})
            entry = mem.get("streamer") or {}
            if not isinstance(entry, dict) or str(entry.get("voice") or "") != old_voice:
                return
            old_ref = str(entry.get("reference_wav") or "")
            keep = bool(old_ref and new_ref and
                        Path(old_ref).resolve() == Path(new_ref).resolve())
            if old_ref and not keep and os.path.exists(old_ref):
                try:
                    rp = Path(old_ref).resolve()
                    if rp.parent == (config.ROOT / "enregistrements").resolve():
                        rp.unlink()
                except Exception:
                    pass
            mem.pop("streamer", None)
            config.save_settings({"voice_memory": mem})
            try:
                from .local import qwen_delete_voice
                qwen_delete_voice(url, old_voice)
            except Exception:
                pass
            HUB.emit("log", {"msg": f"Ancienne voix auto '{old_voice}' remplacée par '{new_voice}'."})

        def _switch_streamer(self, body):
            """Change de streamer en cours de session.

            - voix deja en memoire -> bascule immediate ;
            - streamer inconnu -> capture automatique de 10 s de sa voix, clone
              puis bascule, sans arreter la traduction.
            """
            global _switch_token, _switch_name
            from .local import DEFAULT_QWEN_URL

            streamer = _norm_streamer(body.get("streamer"))
            if not streamer:
                return self._json({"ok": False, "error": "nom du streamer vide"}, 400)
            s = config.load_settings()
            url = str(s.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
            src = str(body.get("source_device") or s.get("source_device")
                      or devices.default_speaker_id() or "")
            if HUB.engine.state != "running":
                config.save_settings({"last_streamer": streamer})
                HUB.emit("log", {"msg": f"Streamer « {streamer} » enregistré : sa voix sera clonée "
                                          "automatiquement au démarrage s'il est inconnu."})
                return self._json({"ok": True, "idle": True, "streamer": streamer})
            with _switch_lock:
                _switch_token += 1
                token = _switch_token
                _switch_name = streamer.lower()
            config.save_settings({"last_streamer": streamer})

            mem = dict(s.get("voice_memory") or {})
            entry = mem.get(streamer.lower()) or {}
            voice = str(entry.get("voice") or "").strip() or _voice_name_for(streamer)
            ref = str(entry.get("reference_wav") or "").strip()
            ref_ok = bool(ref and os.path.exists(ref))
            if ref_ok:
                ref_text = str(entry.get("ref_text") or "")
                if not ref_text and not entry.get("icl"):
                    try:
                        from .local import transcribe_reference
                        ref_text = transcribe_reference(ref)
                    except Exception:
                        ref_text = ""
                HUB.engine.set_voice(voice, ref, ref_text)
                HUB.engine.session_streamer = streamer
                config.save_settings({
                    "local_qwen_voice": voice, "local_reference_wav": ref,
                    "local_reference_ref_text": ref_text, "last_streamer": streamer,
                })
                _remember_streamer(streamer, voice=voice, reference_wav=ref, source=src,
                                   ref_text=ref_text)
                HUB.emit("log", {"msg": f"Changement de streamer : « {streamer} » -> voix '{voice}' "
                                          "(depuis la mémoire, bascule immédiate)."})
                HUB.emit("voice", {"status": "ready", "streamer": streamer, "voice": voice,
                                   "reused": True})
                return self._json({"ok": True, "reused": True, "voice": voice})
            if s.get("auto_clone_streamer") is False:
                HUB.emit("log", {"msg": f"Clonage automatique désactivé : « {streamer} » n'est "
                                          "pas cloné (voix précédente conservée)."})
                HUB.emit("voice", {"status": "skipped", "streamer": streamer, "voice": voice})
                return self._json({"ok": True, "skipped": True, "streamer": streamer})

            HUB.emit("log", {"msg": f"Nouveau streamer « {streamer} » : clonage automatique de sa voix "
                                      "(10 s d'écoute, laisse-le parler)..."})
            HUB.emit("voice", {"status": "cloning", "streamer": streamer, "voice": voice})

            def worker():
                try:
                    req = HUB.engine.request_voice_sample(10.0)
                    mono = req.wait(15.0)
                    with _switch_lock:
                        current = (token == _switch_token and _switch_name == streamer.lower())
                    if req.cancelled or not current:
                        return
                    if mono.size < int(16000 * 2.0):
                        # pas assez d'audio neuf (pause, musique) : on tente les 20 dernieres secondes
                        mono = HUB.engine.snapshot_voice(20.0)
                    out = config.ROOT / "enregistrements" / f"voix_{voice}.wav"
                    r = self._process_reference(mono, 16000, url, voice, out, register=False)
                    with _switch_lock:
                        current = (token == _switch_token and _switch_name == streamer.lower())
                    if not current:
                        return
                    if float(r.get("speech_s") or 0.0) < 2.0:
                        HUB.emit("error", {"msg":
                            f"Voix de « {streamer} » : pas assez de parole claire "
                            f"({r.get('speech_s', 0.0)} s). Laisse-le parler puis change à nouveau "
                            "le nom, ou clique « Capter 8 s du stream »."})
                        HUB.emit("voice", {"status": "error", "streamer": streamer, "voice": voice})
                        return
                    r["registered"] = self._register_if_possible(
                        url, voice, r["path"], r.get("ref_text") or "")
                    HUB.engine.set_voice(voice, r["path"], r.get("ref_text") or "")
                    HUB.engine.session_streamer = streamer
                    config.save_settings({
                        "local_qwen_voice": voice, "local_reference_wav": r["path"],
                        "local_reference_ref_text": r.get("ref_text") or "",
                        "last_streamer": streamer,
                    })
                    _remember_streamer(streamer, voice=voice, reference_wav=r["path"], source=src,
                                       ref_text=r.get("ref_text") or "")
                    msg = (f"Voix de « {streamer} » clonée automatiquement : '{voice}' "
                           f"({r.get('speech_s', 0.0):.1f} s de parole, pic {r['peak']:.3f}).")
                    if not r.get("registered"):
                        msg += " Enregistrement Qwen en attente (serveur inactif)."
                    HUB.emit("log", {"msg": msg})
                    warn = _clone_warning(r)
                    if warn:
                        HUB.emit("log", {"msg": "ATTENTION : " + warn})
                    if r.get("ref_text"):
                        HUB.emit("log", {"msg": f"Texte de référence : \u00ab {r['ref_text']} \u00bb"})
                    HUB.emit("voice", {"status": "ready", "streamer": streamer, "voice": voice,
                                       "cloned": True})
                except Exception as exc:
                    HUB.emit("error", {"msg":
                        f"Clonage automatique de « {streamer} » impossible : {exc}"})
                    HUB.emit("voice", {"status": "error", "streamer": streamer, "voice": voice})

            threading.Thread(target=worker, name="switch-clone", daemon=True).start()
            return self._json({"ok": True, "cloning": True, "streamer": streamer, "voice": voice})

        # ---------------------------------------- arret : enregistre nom + voix
        def _stop_and_save(self, streamer):
            global _switch_token
            with _switch_lock:
                _switch_token += 1  # annule un clonage automatique eventuellement en cours
            s = config.load_settings()
            session_streamer = _norm_streamer(getattr(HUB.engine, "session_streamer", ""))
            active_voice = HUB.engine.active_voice()
            active_ref = HUB.engine.active_reference()
            active_ref_text = HUB.engine.active_ref_text()
            ring = HUB.engine.snapshot_voice(20.0)
            HUB.engine.stop()
            if not streamer:
                return
            try:
                self._save_streamer_on_stop(streamer, s, session_streamer, active_voice,
                                            active_ref, active_ref_text, ring)
            except Exception as exc:
                HUB.emit("error", {"msg": f"Enregistrement de la voix impossible : {exc}"})
                HUB.emit("voice", {"status": "error", "streamer": streamer})

        def _save_streamer_on_stop(self, streamer, s, session_streamer, active_voice,
                                   active_ref, active_ref_text, ring):
            """A l'arret : associe le nom saisi a la voix clonee (ou la clone)."""
            from .local import DEFAULT_QWEN_URL

            url = str(s.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
            src = str(s.get("source_device") or devices.default_speaker_id() or "")
            display = _norm_streamer(streamer)
            voice = _voice_name_for(display)
            mem = dict(s.get("voice_memory") or {})
            entry = mem.get(display.lower()) or {}
            existing_ref = str(entry.get("reference_wav") or "").strip()
            if existing_ref and os.path.exists(existing_ref):
                _remember_streamer(display, voice=str(entry.get("voice") or voice),
                                   reference_wav=existing_ref,
                                   source=str(entry.get("source") or src),
                                   ref_text=str(entry.get("ref_text") or ""))
                config.save_settings({"last_streamer": display})
                HUB.emit("log", {"msg": f"Streamer « {display} » enregistré : voix déjà en mémoire "
                                          f"('{entry.get('voice') or voice}')."})
                HUB.emit("voice", {"status": "ready", "streamer": display,
                                   "voice": str(entry.get("voice") or voice), "reused": True})
                return

            # 1) reutiliser l'echantillon de la session si elle etait pour ce streamer
            #    (ou pour un streamer sans nom / auto "streamer")
            session_low = _norm_streamer(session_streamer).lower()
            same_session = (not session_low or session_low in ("streamer", display.lower()))
            ref = ""
            ref_text = ""
            copied_from = ""
            if active_ref and os.path.exists(active_ref) and same_session:
                ref = active_ref
                ref_text = active_ref_text
                copied_from = active_voice
            speech_s = -1.0
            registered = False
            if ref:
                out = config.ROOT / "enregistrements" / f"voix_{voice}.wav"
                try:
                    if Path(ref).resolve() != out.resolve():
                        shutil.copyfile(ref, out)
                    ref = str(out)
                    registered = self._register_if_possible(url, voice, ref, ref_text)
                except Exception as exc:
                    ref = active_ref  # echantillon partage plutot que rien
                    HUB.emit("log", {"msg": f"Copie de l'échantillon impossible ({exc})."})

            # 2) sinon prendre les dernieres secondes du stream (buffer tournant)
            if not ref:
                mono = np.asarray(ring, dtype=np.float32).reshape(-1) if ring is not None \
                    else np.zeros(0, dtype=np.float32)
                if mono.size:
                    out = config.ROOT / "enregistrements" / f"voix_{voice}.wav"
                    r = self._process_reference(mono, 16000, url, voice, out, register=False)
                    speech_s = float(r.get("speech_s") or 0.0)
                    if speech_s >= 2.0:
                        ref = r["path"]
                        ref_text = r.get("ref_text") or ""
                        registered = self._register_if_possible(url, voice, ref, ref_text)
                    else:
                        try:
                            Path(r["path"]).unlink()
                        except Exception:
                            pass

            if ref:
                _remember_streamer(display, voice=voice, reference_wav=ref, source=src,
                                   ref_text=ref_text)
                config.save_settings({
                    "local_qwen_voice": voice, "local_reference_wav": ref,
                    "local_reference_ref_text": ref_text, "last_streamer": display,
                })
                if copied_from and copied_from != voice and session_low in ("", "streamer"):
                    self._forget_auto_streamer(copied_from, voice, url, ref)
                extra = f", {speech_s:.1f} s de parole" if speech_s >= 0 else ""
                msg = f"Streamer « {display} » et voix clonee '{voice}' enregistrés{extra}."
                if not registered:
                    msg += " Enregistrement Qwen en attente (serveur inactif)."
                HUB.emit("log", {"msg": msg})
                HUB.emit("voice", {"status": "ready", "streamer": display, "voice": voice,
                                   "saved": True})
            else:
                _remember_streamer(display, voice=voice)
                config.save_settings({"last_streamer": display})
                HUB.emit("log", {"msg":
                    f"Streamer « {display} » enregistré, mais pas assez de parole claire pour "
                    "cloner sa voix. Relance la traduction en le laissant parler, ou clique "
                    "« Capter 8 s du stream »."})
                HUB.emit("voice", {"status": "error", "streamer": display, "voice": voice})

        def _voices_payload(self):
            """Voix clonees : memoire (nom du streamer) + voix presentes cote Qwen."""
            from .local import DEFAULT_QWEN_URL, qwen_health, qwen_list_voices

            s = config.load_settings()
            url = str(s.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
            known = []
            if qwen_health(url):
                known = [str(v.get("name")) for v in qwen_list_voices(url) if v.get("name")]
            mem = dict(s.get("voice_memory") or {})
            out = []
            seen = set()
            for key, e in mem.items():
                if not isinstance(e, dict):
                    e = {}
                voice = str(e.get("voice") or _voice_name_for(e.get("streamer") or key))
                ref = str(e.get("reference_wav") or "")
                out.append({"streamer": str(e.get("streamer") or key), "voice": voice,
                            "in_qwen": voice in known, "reference": bool(ref and os.path.exists(ref)),
                            "updated": str(e.get("updated") or "")})
                seen.add(voice)
            for v in known:
                if v not in seen:
                    out.append({"streamer": "", "voice": v, "in_qwen": True,
                                "reference": False, "updated": ""})
            out.sort(key=lambda x: ((x.get("streamer") or "~").lower(), x["voice"]))
            return {"ok": True, "qwen_ready": bool(known), "voices": out}

        def _reset_voice(self, body):
            """Efface une voix clonee : memoire, echantillon et voix cote Qwen."""
            from .local import DEFAULT_QWEN_URL, qwen_delete_voice, qwen_health

            s = config.load_settings()
            url = str(s.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
            mem = dict(s.get("voice_memory") or {})
            streamer = _norm_streamer(body.get("streamer"))
            key = streamer.lower()
            voice = str(body.get("voice") or _norm_streamer(body.get("voice"))).strip()
            if not voice and key in mem:
                voice = str((mem.get(key) or {}).get("voice") or _voice_name_for(streamer))
            if not voice:
                return self._json({"ok": False, "error": "voix inconnue"}, 400)
            removed = False
            enreg = (config.ROOT / "enregistrements").resolve()
            for k, e in list(mem.items()):
                if not isinstance(e, dict):
                    e = {}
                if k == key or str(e.get("voice") or "") == voice:
                    ref = str(e.get("reference_wav") or "")
                    try:
                        rp = Path(ref).resolve() if ref else None
                        if rp is not None and rp.exists() and rp.parent == enreg:
                            rp.unlink()
                    except Exception:
                        pass
                    mem.pop(k, None)
                    removed = True
            config.save_settings({"voice_memory": mem})
            deleted = False
            err = ""
            if qwen_health(url):
                try:
                    deleted = qwen_delete_voice(url, voice)
                except Exception as exc:
                    err = str(exc)[:160]
            else:
                err = "serveur Qwen3-TTS inactif (voix non supprimée côté serveur)"
            if str(s.get("local_qwen_voice") or "") == voice:
                config.save_settings({"local_qwen_voice": "", "local_reference_wav": "",
                                      "local_reference_ref_text": ""})
            HUB.emit("log", {"msg": f"Voix '{voice}' réinitialisée" + (" (mémoire + Qwen)." if deleted else ".")})
            return self._json({"ok": True, "voice": voice, "removed": removed,
                               "qwen_deleted": deleted, "warning": err})

        def _capture_voice(self, body):
            """Capture N secondes du son joue (loopback) et clone la voix cote Qwen3-TTS."""
            from .local import DEFAULT_QWEN_URL, DEFAULT_QWEN_VOICE, qwen_health

            try:
                seconds = float(body.get("seconds") or 8.0)
            except (TypeError, ValueError):
                seconds = 8.0
            seconds = max(3.0, min(seconds, 15.0))
            s = config.load_settings()
            url = str(s.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
            streamer = _norm_streamer(body.get("streamer"))
            if streamer:
                name = _voice_name_for(streamer)
            else:
                name = str(s.get("local_qwen_voice") or DEFAULT_QWEN_VOICE).strip() or DEFAULT_QWEN_VOICE
            if not qwen_health(url):
                HUB.emit("log", {"msg":
                    f"Serveur Qwen3-TTS injoignable sur {url} : l'échantillon est capturé et "
                    "conservé, le clone sera enregistré dès que le serveur répondra."})
            src = body.get("source_device") or s.get("source_device") or devices.default_speaker_id()
            out = (config.ROOT / "enregistrements" / f"voix_{name}.wav") if name else (config.ROOT / "enregistrements" / "voix_reference.wav")
            try:
                r = self._capture_and_register(seconds, src, url, name, ref_path=str(out))
            except Exception as exc:
                return self._json({"ok": False, "error": f"Capture impossible : {exc}"}, 500)
            saved = {"local_reference_wav": r["path"], "local_qwen_voice": name,
                     "local_reference_ref_text": r.get("ref_text") or ""}
            if streamer:
                saved["last_streamer"] = streamer
            config.save_settings(saved)
            if streamer:
                _remember_streamer(streamer, voice=name, reference_wav=r["path"], source=src,
                                   ref_text=r.get("ref_text") or "")
            msg = f"Voix clonee '{name}' capturee ({r.get('speech_s', 0.0):.1f} s de parole, " \
                  f"pic {r['peak']:.3f}, " + (
                      "clone complet" if r.get("ref_text") else "clone simplifie") + ")."
            warn = _clone_warning(r)
            if warn:
                msg += " ATTENTION : " + warn
            HUB.emit("log", {"msg": msg})
            if r.get("ref_text"):
                HUB.emit("log", {"msg": f"Texte de reference ({r.get('speech_s', 0.0):.1f} s) : "
                                          f"\u00ab {r['ref_text']} \u00bb"})
            return self._json({"ok": True, "seconds": seconds, "peak": round(r["peak"], 3),
                               "path": r["path"], "voice": name, "streamer": streamer,
                               "ref_text": r.get("ref_text") or "",
                               "speech_s": r.get("speech_s", 0.0),
                               "warning": warn})

        def _sse(self):
            q = HUB.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.wfile.write(b": connecte\n\n")
                self.wfile.flush()
                # etat initial (dernier doublage de video inclus, pour retrouver le lecteur)
                initial = json.dumps({"type": "snapshot", **HUB.last,
                                      "dub": dub.MANAGER.status().get("job")}, ensure_ascii=False)
                self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                HUB.unsubscribe(q)

        # ------------------------------------------------------------- POST
        def do_POST(self):
            u = urlparse(self.path)
            p = u.path
            # import de video : flux brut (pas de JSON ni de base64), donc lu avant _body()
            if p == "/api/dub/upload":
                try:
                    return self._dub_upload(parse_qs(u.query))
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 500)
            body = self._body()
            try:
                if p == "/api/dub/start":
                    return self._dub_start(body)
                if p == "/api/dub/url":
                    return self._dub_url(body)
                if p == "/api/dub/cancel":
                    return self._json({"ok": True, "cancelled": dub.MANAGER.cancel()})
                if p == "/api/start":
                    s = config.load_settings()
                    # "" est une valeur valide : "aucune sortie directe"
                    src = body["source_device"] if "source_device" in body else s.get("source_device", "")
                    out = body["output_device"] if "output_device" in body else s.get("output_device", "")
                    src = src or devices.default_speaker_id()
                    streamer = _norm_streamer(body.get("streamer"))
                    patch = {}
                    if "source_device" in body:
                        patch["source_device"] = src
                    if "output_device" in body:
                        patch["output_device"] = out or ""
                    if patch:
                        config.save_settings(patch)
                        s.update(patch)
                    # start bloquant (connexion) dans un thread pour garder l'UI reactive
                    def run():
                        global _switch_token, _switch_name
                        try:
                            with _switch_lock:
                                _switch_token += 1
                                token = _switch_token
                                _switch_name = streamer.lower()
                            # Meme si le streamer est vide (pas de nom dans le champ),
                            # on resout la voix : on reutilise la voix active (dernier
                            # streamer clone) ; si aucune voix connue, on capture
                            # automatiquement (8 s) sous le nom par defaut "streamer".
                            if streamer:
                                target = streamer
                            else:
                                active = str(s.get("local_qwen_voice") or "").strip()
                                target = next(
                                    (_norm_streamer(e.get("streamer") or k)
                                     for k, e in (s.get("voice_memory") or {}).items()
                                     if isinstance(e, dict)
                                     and str(e.get("voice") or "") == active),
                                    "")
                                target = target or _norm_streamer(active) or "streamer"
                            HUB.emit("state", {"state": "connecting",
                                               "detail": f"Voix de « {target} »…"})
                            voice, ref, captured = self._resolve_streamer_voice(target, src, s)
                            # un arret (ou un autre demarrage) est survenu pendant la capture :
                            # on n'ouvre pas la session
                            with _switch_lock:
                                still_wanted = (token == _switch_token)
                            if not still_wanted:
                                HUB.emit("log", {"msg": "Démarrage annulé."})
                                HUB.emit("state", {"state": "idle", "detail": ""})
                                return
                            if voice:
                                s["local_qwen_voice"] = voice
                                s["local_reference_wav"] = ref or ""
                                saved = {"local_qwen_voice": voice, "last_streamer": target,
                                         "local_reference_wav": ref or ""}
                                mem = dict(config.load_settings().get("voice_memory") or {})
                                entry = mem.get(_norm_streamer(target).lower()) or {}
                                ref_text = str(entry.get("ref_text") or "")
                                saved["local_reference_ref_text"] = ref_text
                                s["local_reference_ref_text"] = ref_text
                                config.save_settings(saved)
                                _remember_streamer(target, voice=voice, reference_wav=ref,
                                                   source=src, ref_text=ref_text)
                                HUB.emit("log", {"msg":
                                    f"Voix de « {target} » : {voice}"
                                    + (" (nouvelle capture)" if captured else " (depuis la memoire)") + "."})
                                HUB.emit("voice", {"status": "ready", "streamer": target,
                                                   "voice": voice, "cloned": bool(captured)})
                            HUB.engine.start(s, src, out)
                            HUB.engine.session_streamer = target
                        except Exception as exc:
                            HUB.engine.state = "idle"
                            HUB.emit("error", {"msg": str(exc)})
                            HUB.emit("state", {"state": "idle", "detail": ""})
                    threading.Thread(target=run, daemon=True).start()
                    return self._json({"ok": True})
                if p == "/api/stop":
                    streamer = _norm_streamer(body.get("streamer"))
                    threading.Thread(target=self._stop_and_save, args=(streamer,),
                                     name="stop-save", daemon=True).start()
                    return self._json({"ok": True})
                if p == "/api/switch_streamer":
                    return self._switch_streamer(body)
                if p == "/api/settings":
                    s = config.save_settings(body)
                    HUB.emit("log", {"msg": "Reglages enregistres."})
                    if "local_qwen_model" in body:
                        try:
                            ensure_qwen_server(
                                str(s.get("local_qwen_url") or ""),
                                device=s.get("local_device") or "auto",
                                log=lambda m: HUB.emit("log", {"msg": m}),
                                model=s.get("local_qwen_model") or "auto")
                        except Exception:
                            pass
                    return self._json({"ok": True, "has_api_key": bool(s.get("api_key"))})
                if p == "/api/test_key":
                    # verifie juste que la cle est definie (aucun appel facture)
                    s = config.load_settings()
                    provider = str(s.get("provider") or "local").lower()
                    if provider == "local":
                        return self._json({"ok": True, "has_api_key": True})
                    if provider == "elevenlabs":
                        ok = bool(s.get("elevenlabs_api_key"))
                        return self._json({"ok": ok, "has_api_key": ok})
                    if provider == "fish":
                        ok = bool(s.get("fish_api_key"))
                        return self._json({"ok": ok, "has_api_key": ok})
                    ok = bool(s.get("api_key")) and bool(str(s.get("workspace_id") or "").strip())
                    return self._json({"ok": ok, "has_api_key": bool(s.get("api_key")),
                                       "has_workspace": bool(str(s.get("workspace_id") or "").strip())})
                if p == "/api/capture_voice":
                    return self._capture_voice(body)
                if p == "/api/voices/reset":
                    return self._reset_voice(body)
                if p == "/api/open_page":
                    pages = {
                        "fish": "https://fish.audio/app/api-keys",
                        "elevenlabs": "https://elevenlabs.io/app/settings/api-keys",
                        "alibaba": "https://modelstudio.console.alibabacloud.com/",
                    }
                    url = pages.get(str(body.get("page") or ""))
                    if not url:
                        return self._json({"ok": False, "error": "page inconnue"}, 400)
                    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
                    return self._json({"ok": True, "url": url})
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)}, 500)
            return self._json({"error": "not found"}, 404)

    return Handler


def run(open_browser: bool = True) -> None:
    settings = config.load_settings()
    port = settings.get("portal_port", 8765)
    host = (os.environ.get("QTL_HOST")
            or str(settings.get("portal_host") or "0.0.0.0")).strip() or "0.0.0.0"
    httpd = None
    for essai_host in ([host, "127.0.0.1"] if host != "127.0.0.1" else ["127.0.0.1"]):
        for attempt in range(10):
            try:
                httpd = ThreadingHTTPServer((essai_host, port + attempt), make_handler())
                port = port + attempt
                host = essai_host
                break
            except OSError:
                continue
        if httpd is not None:
            break
    if httpd is None:
        raise SystemExit("Impossible d'ouvrir un port local.")
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{port}/"
    print(f"Interface : {url}")
    if host not in ("127.0.0.1", "localhost"):
        ip_lan = lan_ip()
        if ip_lan:
            print(f"Telephone (meme Wi-Fi) : http://{ip_lan}:{port}/")

    def _say(msg):
        HUB.emit("log", {"msg": msg})

    # clone vocal : on demarre le serveur Qwen3-TTS local si besoin et si demande
    local_tts = str(settings.get("local_tts_engine") or "auto").lower()
    if (str(settings.get("provider") or "local").lower() == "local"
            and settings.get("local_qwen_autostart", True)
            and local_tts in ("auto", "qwen3tts")):
        ensure_qwen_server(str(settings.get("local_qwen_url") or ""),
                           device=settings.get("local_device") or "auto", log=_say,
                           model=settings.get("local_qwen_model") or "auto")

    # traduction locale gratuite Index-Translate-2B (sans cle) si choisie ou en auto
    if str(settings.get("translate_backend") or "auto").lower() in ("index_translate", "auto"):
        try:
            from .local_mt import ensure_index_server
            ensure_index_server(log=_say)
        except Exception as exc:
            _say(f"Traduction locale Index-Translate indisponible : {exc}")

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            dub.MANAGER.cancel()
        except Exception:
            pass
        try:
            HUB.engine.stop()
        except Exception:
            pass
        stop_qwen_server()
        try:
            from .local_mt import stop_index_server
            stop_index_server()
        except Exception:
            pass
        httpd.server_close()
