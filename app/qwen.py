"""Client WebSocket pour Qwen LiveTranslate (traduction vocale temps reel).

Protocole (docs Alibaba Model Studio, "Real-time speech/audio-video translation") :
  - URL  : wss://<WorkspaceId>.<region>.maas.aliyuncs.com/api-ws/v1/realtime?model=<modele>
  - Auth : header  Authorization: Bearer DASHSCOPE_API_KEY
  - On envoie du PCM 16 kHz mono 16 bits base64 (input_audio_buffer.append)
  - On recoit response.audio.delta (PCM 24 kHz base64) + sous-titres
  - Pour terminer proprement : session.finish puis attendre session.finished

Ce module ne fait AUCUNE I/O audio : il expose on_audio / on_caption / ...
Il reste donc testable hors ligne avec un faux serveur.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import websocket

MODEL = "qwen3.8-livetranslate-flash-realtime"
REGIONS = {
    "singapore": "ap-southeast-1",
    "beijing": "cn-beijing",
}

# timeouts courts : recv() doit rendre la main regulierement pour pouvoir s'arreter
_SOCKET_TIMEOUT_S = 1.0
_SEND_TIMEOUT_S = 10.0


LEGACY_HOSTS = {
    # domaines historiques : pas besoin de WorkspaceId
    "singapore": "dashscope-intl.aliyuncs.com",
    "beijing": "dashscope.aliyuncs.com",
}


def build_url(region: str, workspace_id: str = "", model: str = MODEL, override: str = "") -> str:
    """URL du WebSocket.

    - override non vide : utilise tel quel (la console Model Studio affiche l'URL exacte) ;
    - WorkspaceId fourni : domaine dedie au workspace (recommande par la doc actuelle) ;
    - sinon : domaine historique de la region (Singapour / Pekin), qui fonctionne sans WorkspaceId.
    """
    if override:
        base = override.strip()
        return f"{base}{'&' if '?' in base else '?'}model={model}" if "model=" not in base else base
    reg = REGIONS.get(region, region)
    if workspace_id:
        return f"wss://{workspace_id}.{reg}.maas.aliyuncs.com/api-ws/v1/realtime?model={model}"
    host = LEGACY_HOSTS.get(region, LEGACY_HOSTS["singapore"])
    return f"wss://{host}/api-ws/v1/realtime?model={model}"


@dataclass
class QwenConfig:
    api_key: str
    workspace_id: str = ""
    region: str = "singapore"
    model: str = MODEL
    target_language: str = "fr"
    source_language: str = ""          # "" = detection automatique
    audio_output: bool = True
    voice_clone: bool = True
    voice_clone_frequency: str = "once"  # once (1 personne) | always (plusieurs)
    hotwords: dict = field(default_factory=dict)  # {"terme source": "rendu en francais"}
    endpoint_override: str = ""

    def session_update(self) -> dict:
        is38 = self.model.startswith("qwen3.8")
        is35 = self.model.startswith("qwen3.5")
        if not (is38 or is35):
            raise ValueError(f"Modele non pris en charge : {self.model}")
        session: dict = {}
        translation: dict = {"language": self.target_language}
        if self.hotwords:
            translation["corpus"] = {"phrases": self.hotwords}

        if is38:
            session["input_modalities"] = ["audio"]
            session["output_modalities"] = ["text", "audio"] if self.audio_output else ["text"]
            session["translation"] = translation
            if self.audio_output and self.voice_clone:
                session["enable_voice_clone"] = True
                session["voice_clone_options"] = {"frequency": self.voice_clone_frequency}
                session["audio"] = {"output": {"voice": "default"}}
            return session

        # qwen3.5-...
        session["modalities"] = ["text", "audio"] if self.audio_output else ["text"]
        session["sample_rate"] = 16000
        session["input_audio_format"] = "pcm"
        session["output_audio_format"] = "pcm"
        if self.audio_output and self.voice_clone:
            session["enable_voice_clone"] = True
            session["voice_clone_options"] = {"frequency": self.voice_clone_frequency}
            session["voice"] = "default"
        session["input_audio_transcription"] = {
            "model": "qwen3-asr-flash-realtime",
            **({"language": self.source_language} if self.source_language else {}),
        }
        session["translation"] = translation
        return session


class QwenSession:
    """Une session de traduction temps reel.

    Callbacks (optionnels, appeles depuis le thread lecteur WebSocket) :
      on_audio(b: bytes)        PCM 16 bits mono 24 kHz de la traduction
      on_caption_fr(str)        texte francais du dernier segment (sous-titre)
      on_caption_src(str)       texte source du dernier segment
      on_status(str)            messages d'etat
      on_error(str)             erreurs serveur / reseau
      on_usage(dict)            consommation de tokens (dernier response.done)
      on_finished()             session terminee (ou connexion coupee)
    """

    def __init__(
        self,
        cfg: QwenConfig,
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

        self.url = build_url(cfg.region, cfg.workspace_id, cfg.model, cfg.endpoint_override)
        self._ws: Optional[websocket.WebSocket] = None
        self._send_lock = threading.Lock()
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._stopping = threading.Event()
        self._closed = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._fr: dict = {}
        self._src: dict = {}
        self._last_error = ""
        self.usage: dict = {}

    # ------------------------------------------------------------- cycle de vie
    def start(self, timeout: float = 20.0) -> None:
        headers = [f"Authorization: Bearer {self.cfg.api_key}"]
        self.on_status(f"Connexion a Qwen ({self.cfg.region})...")
        try:
            self._ws = websocket.create_connection(self.url, header=headers, timeout=timeout)
        except websocket.WebSocketBadStatusException as exc:
            status = getattr(exc, "status_code", None) or "?"
            body = ""
            resp = getattr(exc, "resp_body", None)
            if isinstance(resp, bytes):
                body = resp[:300].decode("utf-8", "replace")
            if str(status) == "401":
                raise RuntimeError(
                    "Cle API refusee (401). Verifie DASHSCOPE_API_KEY et qu'elle appartient a la bonne region."
                ) from exc
            if str(status) == "404":
                raise RuntimeError(
                    f"Endpoint introuvable (404) : {self.url}. Verifie le WorkspaceId / la region / le nom du modele."
                ) from exc
            raise RuntimeError(f"Connexion refusee par Qwen ({status}) : {body or exc}") from exc
        except Exception as exc:
            raise RuntimeError(f"Connexion impossible a {self.url} : {exc}") from exc
        try:
            self._ws.settimeout(_SOCKET_TIMEOUT_S)
            self._ws.sock.settimeout(_SOCKET_TIMEOUT_S)
        except Exception:
            pass
        self._reader = threading.Thread(target=self._read_loop, name="qwen-reader", daemon=True)
        self._reader.start()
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
        hint = self._last_error or "pas de confirmation 'session.updated'"
        raise RuntimeError(
            "Qwen n'a pas valide la session (cle API, WorkspaceId ou region). "
            f"Detail : {hint}"
        )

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
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm16).decode("ascii"),
        })

    def wait_finished(self, timeout: float = 8.0) -> None:
        self._finished.wait(timeout)

    def finish(self, wait: float = 8.0) -> None:
        """Envoi de session.finish + attente de session.finished (fin sans perte)."""
        if self.is_running:
            self._stopping.set()
            try:
                self._send({"type": "session.finish"})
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
                        self.on_error(f"Connexion Qwen coupee : {exc}")
                    break
                if not raw:
                    if not self._stopping.is_set() and not self._closed.is_set():
                        interrupted = True
                        self.on_error("Connexion Qwen fermee par le serveur.")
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
                self.on_error("Connexion Qwen terminee.")
            self.on_finished()

    # -------------------------------------------------------------- traitements
    def _handle(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "session.created":
            self._send({"type": "session.update", "session": self.cfg.session_update()})
            return
        if t == "session.updated":
            self._ready.set()
            self.on_status("Session Qwen prete.")
            return
        if t == "error" or ev.get("code"):
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            msg = err.get("message") or ev.get("message") or ev.get("code") or "erreur inconnue"
            code = err.get("code") or ""
            self._last_error = f"{code} {msg}".strip()
            self.on_error(f"Qwen : {self._last_error}")
            return
        if t == "conversation.item.input_audio_transcription.failed":
            err = ev.get("error") or {}
            self.on_error(f"Reconnaissance vocale : {err.get('message', 'echec')}")
            return
        if t == "response.audio.delta":
            delta = ev.get("delta")
            if delta:
                self.on_audio(base64.b64decode(delta))
            return
        if t in ("response.text.delta", "response.audio_transcript.delta"):
            self._fr[ev.get("item_id") or ""] = self._fr.get(ev.get("item_id") or "", "") + ev.get("delta", "")
            self.on_caption_fr(self._fr[ev.get("item_id") or ""])
            return
        if t == "response.text.text":
            text = (ev.get("text") or "") + (ev.get("stash") or "")
            self._fr[ev.get("item_id") or ""] = text
            self.on_caption_fr(text)
            return
        if t == "response.audio_transcript.text":
            text = (ev.get("text") or "") + (ev.get("stash") or "")
            self._fr[ev.get("item_id") or ""] = text
            self.on_caption_fr(text)
            return
        if t == "response.text.done":
            text = ev.get("text") or self._fr.get(ev.get("item_id") or "", "")
            self._fr[ev.get("item_id") or ""] = text
            self.on_caption_fr(text)
            return
        if t == "response.audio_transcript.done":
            text = ev.get("transcript") or self._fr.get(ev.get("item_id") or "", "")
            self._fr[ev.get("item_id") or ""] = text
            self.on_caption_fr(text)
            return
        if t == "conversation.item.input_audio_transcription.delta":
            key = ev.get("item_id") or ""
            self._src[key] = self._src.get(key, "") + ev.get("delta", "")
            self.on_caption_src(self._src[key])
            return
        if t == "conversation.item.input_audio_transcription.text":
            key = ev.get("item_id") or ""
            self._src[key] = (ev.get("text") or "") + (ev.get("stash") or "")
            self.on_caption_src(self._src[key])
            return
        if t == "conversation.item.input_audio_transcription.completed":
            key = ev.get("item_id") or ""
            self._src[key] = ev.get("transcript") or self._src.get(key, "")
            self.on_caption_src(self._src[key])
            return
        if t == "response.done":
            resp = ev.get("response") or {}
            if resp.get("status") not in (None, "completed"):
                self.on_error(f"Reponse Qwen {resp.get('status')} : {resp.get('status_details') or ''}")
            usage = resp.get("usage")
            if isinstance(usage, dict) and usage:
                self.usage = usage
                self.on_usage(usage)
            return
        if t == "session.finished":
            self._finished.set()
