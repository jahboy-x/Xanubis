"""Client WebSocket pour ElevenLabs Realtime Translation (traduction vocale temps reel).

Equivalent de qwen.py, mais pour le service ElevenLabs :
  - URL  : wss://api.elevenlabs.io/v1/translation/realtime
           ?target_language=fr&voice_id=<id>&tts_model_id=<modele>
  - Auth : header  xi-api-key: ELEVENLABS_API_KEY
  - On envoie du PCM 16 kHz mono 16 bits base64 (message input_audio_chunk)
  - On recoit l'audio traduit en base64 + la transcription source (partial/final)
    + le texte traduit en francais
  - La voix de sortie est celle de `voice_id` : c'est le clone de la voix du
    streamer, cree au prealable cote ElevenLabs (Instant Voice Clone), dont on
    colle l'identifiant ici.

/!\\ L'API "Realtime Translation" d'ElevenLabs est reservee aux workspaces
entreprise (changelog ElevenLabs, octobre 2026). Le plan gratuit ne la couvre pas.

Ce module ne fait AUCUNE I/O audio : il expose on_audio / on_caption / ...
Il reste donc testable hors ligne avec un faux serveur.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlencode

import websocket

API_HOST = "wss://api.elevenlabs.io"
API_PATH = "/v1/translation/realtime"
DEFAULT_MODEL = "eleven_v4_turbo"
MODELS = ("eleven_flash_v2_5", "eleven_v3", "eleven_v4_turbo")

# timeouts courts : recv() doit rendre la main regulierement pour pouvoir s'arreter
_SOCKET_TIMEOUT_S = 1.0
_SEND_TIMEOUT_S = 10.0


def build_url(
    target_language: str = "fr",
    source_language: str = "",
    voice_id: str = "",
    model: str = DEFAULT_MODEL,
    override: str = "",
) -> str:
    """URL du WebSocket de traduction temps reel.

    - override non vide : on part de cette base (proxy, region dediee) ;
    - sinon : endpoint public d'ElevenLabs.
    Les parametres de traduction sont toujours ajoutes en query string.
    """
    params: dict = {"target_language": target_language}
    if source_language:
        params["source_language"] = source_language
    if voice_id:
        params["voice_id"] = voice_id
    if model:
        params["tts_model_id"] = model
    query = urlencode(params)
    if override:
        base = override.strip()
        return f"{base}{'&' if '?' in base else '?'}{query}"
    return f"{API_HOST}{API_PATH}?{query}"


@dataclass
class ElevenLabsConfig:
    api_key: str
    voice_id: str = ""
    target_language: str = "fr"
    source_language: str = ""          # "" = detection automatique
    model: str = DEFAULT_MODEL
    endpoint_override: str = ""


def _first_str(ev: dict, *keys: str) -> str:
    for k in keys:
        v = ev.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


class ElevenLabsSession:
    """Une session de traduction temps reel ElevenLabs.

    Memes callbacks que QwenSession (appeles depuis le thread lecteur) :
      on_audio(bytes)         PCM 16 bits mono de la traduction
      on_caption_fr(str)      texte francais traduit
      on_caption_src(str)     transcription de la source
      on_status(str)          messages d'etat
      on_error(str)           erreurs serveur / reseau
      on_usage(dict)          consommation (non fournie par ElevenLabs : laisse vide)
      on_finished()           session terminee (ou connexion coupee)
    """

    def __init__(
        self,
        cfg: ElevenLabsConfig,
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

        self.url = build_url(
            cfg.target_language, cfg.source_language, cfg.voice_id, cfg.model, cfg.endpoint_override
        )
        self._ws: Optional[websocket.WebSocket] = None
        self._send_lock = threading.Lock()
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._stopping = threading.Event()
        self._closed = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._fr = ""
        self._last_error = ""
        self.usage: dict = {}

    # ------------------------------------------------------------- cycle de vie
    def start(self, timeout: float = 20.0) -> None:
        headers = [f"xi-api-key: {self.cfg.api_key}"]
        self.on_status("Connexion a ElevenLabs...")
        try:
            self._ws = websocket.create_connection(self.url, header=headers, timeout=timeout)
        except websocket.WebSocketBadStatusException as exc:
            status = getattr(exc, "status_code", None) or "?"
            if str(status) == "401":
                raise RuntimeError(
                    "Cle API ElevenLabs refusee (401). Verifie ELEVENLABS_API_KEY."
                ) from exc
            if str(status) == "403":
                raise RuntimeError(
                    "Acces refuse (403) : la traduction temps reel ElevenLabs est reservee "
                    "aux offres entreprise."
                ) from exc
            raise RuntimeError(f"Connexion refusee par ElevenLabs ({status}).") from exc
        except Exception as exc:
            raise RuntimeError(f"Connexion impossible a ElevenLabs : {exc}") from exc
        try:
            self._ws.settimeout(_SOCKET_TIMEOUT_S)
            self._ws.sock.settimeout(_SOCKET_TIMEOUT_S)
        except Exception:
            pass
        self._reader = threading.Thread(target=self._read_loop, name="elevenlabs-reader", daemon=True)
        self._reader.start()
        # Pas de handshake documente : la connexion ouverte suffit, on envoie l'audio.
        self._ready.set()
        self.on_status("Session ElevenLabs prete.")

    @property
    def is_running(self) -> bool:
        return self._ready.is_set() and not self._stopping.is_set() and not self._closed.is_set()

    def _send(self, payload: dict) -> None:
        data = json.dumps(payload)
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
                ws.send(data)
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
        self._send({
            "type": "input_audio_chunk",
            "audio": base64.b64encode(pcm16).decode("ascii"),
        })

    def wait_finished(self, timeout: float = 8.0) -> None:
        self._finished.wait(timeout)

    def finish(self, wait: float = 8.0) -> None:
        """Envoi d'un dernier chunk vide puis fermeture."""
        if self.is_running:
            self._stopping.set()
            try:
                self._send({"type": "input_audio_chunk", "audio": ""})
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
                        self.on_error(f"Connexion ElevenLabs coupee : {exc}")
                    break
                if not raw:
                    if not self._stopping.is_set() and not self._closed.is_set():
                        interrupted = True
                        self.on_error("Connexion ElevenLabs fermee par le serveur.")
                    break
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                try:
                    self._handle(ev)
                except Exception as exc:  # ne jamais tuer le lecteur
                    self.on_error(f"Erreur de traitement d'evenement : {exc}")
        finally:
            self._ready.clear()
            self._closed.set()
            if not interrupted and not self._stopping.is_set():
                self.on_error("Connexion ElevenLabs terminee.")
            self.on_finished()

    # -------------------------------------------------------------- traitements
    def _handle(self, ev: dict) -> None:
        t = str(ev.get("type") or "").lower()

        # erreurs
        if t in ("error", "session_error") or isinstance(ev.get("error"), dict):
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            msg = err.get("message") or ev.get("message") or err.get("code") or "erreur inconnue"
            self._last_error = str(msg)
            self.on_error(f"ElevenLabs : {self._last_error}")
            return

        # audio traduit (base64) : le nom exact du champ peut varier, on tolere
        audio_b64 = _first_str(ev, "audio", "audio_base64", "audio_content")
        if audio_b64:
            try:
                self.on_audio(base64.b64decode(audio_b64))
            except Exception:
                pass

        text = _first_str(ev, "text", "transcript")
        translated = _first_str(ev, "translation", "translated_text", "translated_transcript")

        if translated:
            self._fr = translated
            self.on_caption_fr(self._fr)
        elif "translat" in t and text:
            self._fr = text
            self.on_caption_fr(self._fr)
        elif "transcript" in t:
            if text:
                self.on_caption_src(text)
        elif text and t not in ("session_started", "translation_started", "ready"):
            # par defaut, un texte sans autre indication est la transcription source
            self.on_caption_src(text)
