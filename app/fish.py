"""Fish Audio : traduction vocale temps reel = ASR -> traduction locale -> TTS voix clonee.

Fish Audio n'expose pas d'endpoint unique "parole -> parole traduite" comme Qwen
LiveTranslate ; sa documentation recommande d'assembler soi-meme les briques
(option "Your own pipeline"). On enchaine donc trois etapes :
  1. ASR temps reel  : WebSocket MessagePack (transcribe-stream-2) -> texte source
  2. Traduction      : locale et gratuite (app.translate : Argos ou deep-translator)
  3. Synthese        : POST /v1/tts avec `reference_id` = voix clonee du streamer

Ce module ne fait AUCUNE I/O audio : il expose on_audio / on_caption / ...
Il reste donc testable hors ligne avec un faux serveur.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterator, Optional
from urllib.parse import urlencode

import msgpack
import websocket

from .translate import translate_text

ASR_HOST = "wss://api.fish.audio"
ASR_PATH = "/v1/asr/realtime"
TTS_URL = "https://api.fish.audio/v1/tts"

DEFAULT_ASR_MODEL = "transcribe-stream-2"
DEFAULT_TTS_MODEL = "s3-pro"
TTS_MODELS = ("s3-pro", "s3-pro-free", "s2-pro", "s2.1-pro", "drama-3")

INPUT_RATE = 16000   # format envoye par le moteur au service de reconnaissance
OUTPUT_RATE = 24000  # PCM 16 bits mono renvoye par la synthese

# timeouts courts : recv() doit rendre la main regulierement pour pouvoir s'arreter
_SOCKET_TIMEOUT_S = 1.0
_SEND_TIMEOUT_S = 10.0
_TTS_READ_BYTES = 4800  # 100 ms a 24 kHz

_SPEAKER_TAG = re.compile(r"<\|speaker:\d+\|>")


def build_asr_url(model: str = DEFAULT_ASR_MODEL, override: str = "") -> str:
    """URL du WebSocket de reconnaissance vocale (le modele passe en query string)."""
    base = (override or "").strip() or f"{ASR_HOST}{ASR_PATH}"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}{urlencode({'model': model})}"


def _clean(text) -> str:
    if not isinstance(text, str):
        return ""
    return _SPEAKER_TAG.sub("", text).strip()


@dataclass
class FishConfig:
    api_key: str
    voice_id: str = ""                    # reference_id de la voix clonee du streamer
    model: str = DEFAULT_TTS_MODEL        # modele de synthese
    asr_model: str = DEFAULT_ASR_MODEL    # modele de reconnaissance vocale
    target_language: str = "fr"
    source_language: str = ""             # "" = detection automatique
    latency: str = "balanced"             # normal | balanced | low
    backend: str = "auto"                 # moteur de traduction (argos / deeptranslator / auto)
    asr_endpoint_override: str = ""
    tts_endpoint_override: str = ""

    def tts_url(self) -> str:
        return (self.tts_endpoint_override or "").strip() or TTS_URL

    def tts_body(self, text: str) -> dict:
        body = {
            "text": text,
            "format": "pcm",
            "sample_rate": OUTPUT_RATE,
            "latency": self.latency,
        }
        if self.voice_id:
            body["reference_id"] = self.voice_id
        return body


def _http_tts_stream(url: str, api_key: str, model: str, body: dict, stop: threading.Event) -> Iterator[bytes]:
    """Appelle POST /v1/tts et rend les morceaux de PCM au fur et a mesure."""
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "model": model,
    }
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        while not stop.is_set():
            chunk = resp.read(_TTS_READ_BYTES)
            if not chunk:
                break
            yield chunk


class FishSession:
    """Une session de traduction temps reel Fish Audio.

    Memes callbacks que QwenSession (appeles depuis le thread lecteur / synthese) :
      on_audio(bytes)         PCM 16 bits mono 24 kHz de la traduction
      on_caption_fr(str)      texte francais traduit
      on_caption_src(str)     transcription de la source
      on_status(str)          messages d'etat
      on_error(str)           erreurs serveur / reseau
      on_usage(dict)          consommation (non fournie par Fish : laisse vide)
      on_finished()           session terminee (ou connexion coupee)
    """

    def __init__(
        self,
        cfg: FishConfig,
        on_audio: Optional[Callable[[bytes], None]] = None,
        on_caption_fr: Optional[Callable[[str], None]] = None,
        on_caption_src: Optional[Callable[[str], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_usage: Optional[Callable[[dict], None]] = None,
        on_finished: Optional[Callable[[], None]] = None,
    ):
        self.cfg = cfg
        self.on_audio = on_audio or (lambda b: None)
        self.on_caption_fr = on_caption_fr or (lambda s: None)
        self.on_caption_src = on_caption_src or (lambda s: None)
        self.on_status = on_status or (lambda s: None)
        self.on_error = on_error or (lambda s: None)
        self.on_usage = on_usage or (lambda u: None)
        self.on_finished = on_finished or (lambda: None)

        self.url = build_asr_url(cfg.asr_model, cfg.asr_endpoint_override)
        self._ws: Optional[websocket.WebSocket] = None
        self._send_lock = threading.Lock()
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._stopping = threading.Event()
        self._closed = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._worker: Optional[threading.Thread] = None
        self._segments: queue.Queue = queue.Queue()
        self._last_error = ""
        self.usage: dict = {}

    # ------------------------------------------------------------- cycle de vie
    def start(self, timeout: float = 20.0) -> None:
        headers = [f"Authorization: Bearer {self.cfg.api_key}"]
        self.on_status("Connexion a Fish Audio (reconnaissance vocale)...")
        try:
            self._ws = websocket.create_connection(self.url, header=headers, timeout=timeout)
        except websocket.WebSocketBadStatusException as exc:
            status = getattr(exc, "status_code", None) or "?"
            if str(status) == "401":
                raise RuntimeError(
                    "Cle API Fish Audio refusee (401). Verifie FISH_API_KEY dans l'onglet Reglages."
                ) from exc
            raise RuntimeError(f"Connexion refusee par Fish Audio ({status}).") from exc
        except Exception as exc:
            raise RuntimeError(f"Connexion impossible a {self.url} : {exc}") from exc
        try:
            self._ws.settimeout(_SOCKET_TIMEOUT_S)
            self._ws.sock.settimeout(_SOCKET_TIMEOUT_S)
        except Exception:
            pass
        self._reader = threading.Thread(target=self._read_loop, name="fish-reader", daemon=True)
        self._reader.start()
        self._worker = threading.Thread(target=self._work_loop, name="fish-tts", daemon=True)
        self._worker.start()
        # 1er message obligatoire : config (MessagePack, frame binaire)
        self._send_bin({
            "type": "config",
            "audio": {"format": "pcm_s16le", "sample_rate": INPUT_RATE, "channels": 1},
            "turn_detection": {"mode": "auto"},
            "results": {"drafts": True, "diarize": False, "tag_audio_events": False},
        })
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._ready.is_set():
                return
            if self._closed.is_set() or self._last_error:
                break
            time.sleep(0.02)
        if self._ready.is_set():
            return
        self.close()
        raise RuntimeError(
            "Fish Audio n'a pas demarre la session (cle API ou acces refuse). "
            f"Detail : {self._last_error or 'pas de session_started'}"
        )

    @property
    def is_running(self) -> bool:
        return self._ready.is_set() and not self._stopping.is_set() and not self._closed.is_set()

    def _send_bin(self, obj: dict) -> None:
        data = msgpack.packb(obj, use_bin_type=True)
        with self._send_lock:  # un seul expediteur a la fois (websocket-client n'aime pas le partage)
            ws = self._ws
            if ws is None:
                raise RuntimeError("WebSocket ferme")
            setter = getattr(ws, "settimeout", None)
            if callable(setter):
                try:
                    setter(_SEND_TIMEOUT_S)
                except Exception:
                    setter = None
            try:
                ws.send(data, opcode=websocket.ABNF.OPCODE_BINARY)
            finally:
                if callable(setter):
                    try:
                        setter(_SOCKET_TIMEOUT_S)
                    except Exception:
                        pass

    # ------------------------------------------------------------------- audio
    def send_audio(self, pcm16: bytes) -> None:
        if not self.is_running or not pcm16:
            return
        self._send_bin({"type": "audio", "data": pcm16})

    def wait_finished(self, timeout: float = 8.0) -> None:
        self._finished.wait(timeout)

    def finish(self, wait: float = 8.0) -> None:
        """Envoi de audio_done (commente la derniere phrase) puis fermeture."""
        if not self._closed.is_set():
            try:
                self._send_bin({"type": "audio_done"})
            except Exception:
                pass
            self._finished.wait(wait)
        self.close()

    def close(self) -> None:
        self._stopping.set()
        self._ready.clear()
        with self._send_lock:
            ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        self._closed.set()
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=2.0)

    # ------------------------------------------------------------------ lecteur
    def _read_loop(self) -> None:
        ws = self._ws
        interrupted = False
        try:
            while not self._closed.is_set() and ws is not None:
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                except Exception as exc:
                    if not self._stopping.is_set() and not self._closed.is_set():
                        interrupted = True
                        self.on_error(f"Connexion Fish Audio coupee : {exc}")
                    break
                if not raw:
                    if not self._stopping.is_set() and not self._closed.is_set():
                        interrupted = True
                        self.on_error("Connexion Fish Audio fermee par le serveur.")
                    break
                if isinstance(raw, str):
                    continue  # le protocole est binaire ; on ignore tout frame texte
                try:
                    ev = msgpack.unpackb(raw, raw=False)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                try:
                    self._handle(ev)
                except Exception as exc:  # ne jamais tuer le lecteur
                    self.on_error(f"Erreur de traitement d'evenement : {exc}")
        finally:
            self._ready.clear()
            self._closed.set()
            if not interrupted and not self._stopping.is_set():
                self.on_error("Connexion Fish Audio terminee.")
            self._finished.set()
            self.on_finished()

    # -------------------------------------------------------------- traitements
    def _handle(self, ev: dict) -> None:
        t = str(ev.get("type") or "")
        if t == "session_started":
            self._ready.set()
            self.on_status("Session Fish Audio prete (reconnaissance vocale).")
            return
        if t in ("error", "session_error"):
            msg = ev.get("message") or ev.get("error_type") or "erreur inconnue"
            self._last_error = str(msg)
            self.on_error(f"Fish Audio : {self._last_error}")
            return
        if t == "draft":
            text = _clean(ev.get("text"))
            if text:
                self.on_caption_src(text)
            return
        if t == "committed":
            if ev.get("user_turn") is False:
                return  # bruit / autre voix : on ne traduit pas
            text = _clean(ev.get("text"))
            if not text:
                return
            self.on_caption_src(text)
            lang = ev.get("language_code") or self.cfg.source_language
            self._segments.put((text, str(lang or "")))
            return
        if t == "session_done":
            self._finished.set()
            return

    # ----------------------------------------------------- traduction + synthese
    def _work_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                text, lang = self._segments.get(timeout=0.2)
            except queue.Empty:
                continue
            if self._stopping.is_set():
                break
            try:
                fr = translate_text(text, source=lang, target=self.cfg.target_language,
                                    backend=self.cfg.backend)
            except Exception as exc:
                self.on_error(f"Traduction impossible : {exc}")
                continue
            if not fr:
                continue
            self.on_caption_fr(fr)
            try:
                for chunk in _http_tts_stream(self.cfg.tts_url(), self.cfg.api_key,
                                              self.cfg.model, self.cfg.tts_body(fr),
                                              self._stopping):
                    self.on_audio(chunk)
            except urllib.error.HTTPError as exc:
                self.on_error(f"Fish Audio TTS refuse ({exc.code}) : {exc.reason}")
            except Exception as exc:
                if not self._stopping.is_set():
                    self.on_error(f"Synthese Fish Audio impossible : {exc}")
