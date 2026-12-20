"""Moteur de traduction : loopback Windows -> 16 kHz -> Qwen -> PCM 24 kHz -> casque.

Flux :
  thread capture   (WASAPI loopback, 16 kHz mono) -> resample 16 kHz -> int16 -> QwenSession.send_audio
  thread lecteur   QwenSession.on_audio -> file -> haut-parleur -> buffer circulaire
  /audio.wav       sert le buffer circulaire a la page locale (ecoute <audio>)
"""
from __future__ import annotations

import collections
import threading
import time
import warnings
import wave
from typing import Optional

import numpy as np
import soundcard as sc

from . import dsp
from .devices import default_speaker_id as devices_default_speaker_id
from .elevenlabs import DEFAULT_MODEL as ELEVENLABS_DEFAULT_MODEL
from .elevenlabs import ElevenLabsConfig, ElevenLabsSession
from .qwen import QwenConfig, QwenSession

CAPTURE_RATE = 48000          # taux natif de la plupart des cartes ; on resample nous-memes
CAPTURE_BLOCK = 4800          # 100 ms
INPUT_RATE = 16000            # format attendu par Qwen
OUTPUT_RATE = 24000           # format renvoye par Qwen (PCM 16 bits mono)
RING_SECONDS = 15.0
MAX_PLAYBACK_LAG = 2.0        # retard max tolere pour la voix traduite (secondes) : reste synchro
MAX_ITEM_SECONDS = 8.0        # une phrase traduite ne doit jamais depasser 8 s


def _float_or(value, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v == v else default


class AudioRing:
    """Buffer circulaire de PCM 16 bits mono 24 kHz (ecoute via la page locale)."""

    def __init__(self, seconds: float = RING_SECONDS, rate: int = OUTPUT_RATE):
        self.capacity = int(rate * seconds)
        self._buf = collections.deque()
        self._size = 0
        self._lock = threading.Lock()
        self.rate = rate

    def write_pcm16(self, raw: bytes) -> None:
        samples = np.frombuffer(raw, dtype="<i2")
        with self._lock:
            self._buf.append(samples.copy())
            self._size += samples.size
            while self._size > self.capacity and self._buf:
                old = self._buf[0]
                drop = min(old.size, self._size - self.capacity)
                if drop >= old.size:
                    self._buf.popleft()
                else:
                    self._buf[0] = old[drop:]
                self._size -= drop

    def snapshot_pcm16(self) -> bytes:
        with self._lock:
            if not self._buf:
                return b""
            return np.concatenate(list(self._buf)).astype("<i2").tobytes()

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self._size = 0


class InputRing:
    """Buffer circulaire du son capte (float32 mono 16 kHz).

    Il garde les dernieres secondes du stream : quand on arrete la traduction,
    on peut y prendre un echantillon de voix sans attendre ni rouvrir le
    peripherique. Il sert aussi de secours si le clone en direct echoue.
    """

    def __init__(self, seconds: float = 30.0, rate: int = INPUT_RATE):
        self.capacity = int(rate * seconds)
        self._buf = collections.deque()
        self._size = 0
        self._lock = threading.Lock()
        self.rate = rate

    def write(self, samples) -> None:
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return
        with self._lock:
            self._buf.append(x.copy())
            self._size += x.size
            while self._size > self.capacity and self._buf:
                old = self._buf[0]
                drop = min(old.size, self._size - self.capacity)
                if drop >= old.size:
                    self._buf.popleft()
                else:
                    self._buf[0] = old[drop:]
                self._size -= drop

    def snapshot(self, seconds: Optional[float] = None) -> np.ndarray:
        with self._lock:
            if not self._buf:
                return np.zeros(0, dtype=np.float32)
            data = np.concatenate(list(self._buf))
        if seconds:
            keep = int(self.rate * max(0.5, float(seconds)))
            data = data[-keep:]
        return np.asarray(data, dtype=np.float32).copy()

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self._size = 0


class VoiceCapture:
    """Capture en direct d'un echantillon de voix (N secondes) pendant une session.

    Le thread de capture du moteur la remplit au fil de l'eau ; on peut donc
    cloner un nouveau streamer sans arreter la traduction et sans ouvrir un
    second enregistreur sur le peripherique.
    """

    def __init__(self, seconds: float, rate: int = INPUT_RATE):
        self.rate = rate
        self.need = int(rate * max(0.5, float(seconds)))
        self._parts: list[np.ndarray] = []
        self._size = 0
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._cancelled = False

    @property
    def done(self) -> bool:
        return self._done.is_set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def feed(self, samples) -> None:
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return
        with self._lock:
            if self._done.is_set():
                return
            self._parts.append(x.copy())
            self._size += x.size
            if self._size >= self.need:
                self._done.set()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._done.set()

    def wait(self, timeout: float = 15.0) -> np.ndarray:
        """Attend la fin de la capture et renvoie les echantillons (16 kHz)."""
        self._done.wait(max(0.1, float(timeout)))
        with self._lock:
            if not self._parts:
                return np.zeros(0, dtype=np.float32)
            data = np.concatenate(self._parts)
            return np.asarray(data[:self.need], dtype=np.float32).copy()


class Engine:
    def __init__(self, emit):
        """emit(type:str, payload:dict) : callback vers l'UI (thread-safe)."""
        self.emit = emit
        self.ring = AudioRing()
        self.input_ring = InputRing()
        self.state = "idle"  # idle | connecting | running | stopping
        self._stop = threading.Event()
        self._session: Optional[QwenSession] = None
        self._threads: list[threading.Thread] = []
        self._save_wav = None
        self._save_orig = None
        self._t0 = 0.0
        self._queue = None
        self._last_caption = {"fr": "", "src": ""}
        self._lock = threading.Lock()
        self._pending = 0.0  # secondes de voix traduite en attente de lecture
        self._q_lock = threading.Lock()
        self._capture_req: Optional[VoiceCapture] = None
        self._capture_req_lock = threading.Lock()
        # nom du streamer utilise par la session en cours (renseigne par le serveur)
        self.session_streamer = ""
        self.stats = {"input_seconds": 0.0, "output_seconds": 0.0, "usage": {}}

    # ---------------------------------------------------------------- helpers
    def _set_state(self, st: str, detail: str = "") -> None:
        self.state = st
        self.emit("state", {"state": st, "detail": detail})

    def _open_wav(self, path, rate):
        w = wave.open(str(path), "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        return w

    # ------------------------------------------------------------------ start
    def start(self, settings: dict, source_id: str, output_id: str) -> None:
        with self._lock:
            if self.state != "idle":
                raise RuntimeError("Une session est deja en cours.")
            self.state = "connecting"
            self._stop.clear()
            self.ring.clear()
            self.input_ring.clear()
            self.session_streamer = ""
            self.cancel_voice_capture()
            self.stats = {"input_seconds": 0.0, "output_seconds": 0.0, "usage": {}}
            self._set_state("connecting", "Ouverture de la session...")

            demo = bool(settings.get("demo"))
            provider = str(settings.get("provider") or "qwen").lower()

            if demo:
                from .fake_qwen import FakeSession as session_cls

                cfg = QwenConfig(api_key="demo")
            elif provider == "local":
                from .local import (DEFAULT_PHONON_MODEL, DEFAULT_QWEN_URL, DEFAULT_QWEN_VOICE,
                                    DEFAULT_WHISPER_MODEL, LocalConfig, LocalSession)
                from .translate import available_backends

                cfg = LocalConfig(
                    target_language=settings.get("target_language", "fr"),
                    source_language=settings.get("source_language", ""),
                    asr_engine=settings.get("local_asr_engine") or "auto",
                    asr_model=settings.get("local_asr_model") or DEFAULT_PHONON_MODEL,
                    whisper_model=settings.get("local_whisper_model") or DEFAULT_WHISPER_MODEL,
                    tts_engine=settings.get("local_tts_engine") or "auto",
                    reference_wav=str(settings.get("local_reference_wav") or "").strip(),
                    reference_ref_text=str(settings.get("local_reference_ref_text") or "").strip(),
                    qwen_url=str(settings.get("local_qwen_url") or "").strip() or DEFAULT_QWEN_URL,
                    qwen_voice=str(settings.get("local_qwen_voice") or "").strip() or DEFAULT_QWEN_VOICE,
                    qwen_similarity=str(settings.get("local_qwen_similarity") or "auto").strip(),
                    backend=settings.get("translate_backend") or "auto",
                    device=settings.get("local_device") or "auto",
                    voice_filter=bool(settings.get("local_voice_filter", True)),
                    voice_filter_threshold=_float_or(settings.get("local_voice_filter_threshold"), 0.40),
                )
                session_cls = LocalSession
                if not available_backends():
                    self._set_state("idle", "Moteur de traduction manquant")
                    raise RuntimeError(
                        "Aucun moteur de traduction locale installe. Installe-en un puis relance : "
                        "pip install argostranslate  (hors ligne)  ou  pip install deep-translator"
                    )
                self.emit("log", {"msg": "Moteur local gratuit : reconnaissance vocale (Phonon/Whisper) + "
                                          "traduction hors ligne + voix (clone Qwen3-TTS si le serveur local "
                                          "est actif, sinon voix Windows)."})
            elif provider == "fish":
                from .fish import DEFAULT_TTS_MODEL as FISH_DEFAULT_MODEL
                from .fish import FishConfig, FishSession
                from .translate import available_backends

                cfg = FishConfig(
                    api_key=str(settings.get("fish_api_key", "") or ""),
                    voice_id=str(settings.get("fish_voice_id", "") or "").strip(),
                    model=settings.get("fish_model") or FISH_DEFAULT_MODEL,
                    asr_model=settings.get("fish_asr_model") or "transcribe-stream-2",
                    target_language=settings.get("target_language", "fr"),
                    source_language=settings.get("source_language", ""),
                    latency=settings.get("fish_latency") or "balanced",
                    backend=settings.get("translate_backend") or "auto",
                    asr_endpoint_override=str(settings.get("fish_endpoint_override") or ""),
                )
                session_cls = FishSession
                if not cfg.api_key:
                    self._set_state("idle", "Cle API manquante")
                    raise RuntimeError(
                        "Cle API FISH_API_KEY absente : renseigne-la dans l'onglet Reglages."
                    )
                if not available_backends():
                    self._set_state("idle", "Moteur de traduction manquant")
                    raise RuntimeError(
                        "Aucun moteur de traduction locale installe. Installe-en un puis relance : "
                        "pip install argostranslate  (hors ligne)  ou  pip install deep-translator"
                    )
                if not cfg.voice_id:
                    self.emit("log", {"msg": "Pas de Voice ID Fish : la voix de sortie sera celle par defaut du modele."})
            elif provider == "elevenlabs":
                cfg = ElevenLabsConfig(
                    api_key=str(settings.get("elevenlabs_api_key", "") or ""),
                    voice_id=str(settings.get("elevenlabs_voice_id", "") or "").strip(),
                    target_language=settings.get("target_language", "fr"),
                    source_language=settings.get("source_language", ""),
                    model=settings.get("elevenlabs_model") or ELEVENLABS_DEFAULT_MODEL,
                    endpoint_override=str(settings.get("elevenlabs_endpoint_override") or ""),
                )
                session_cls = ElevenLabsSession
                if not cfg.api_key:
                    self._set_state("idle", "Cle API manquante")
                    raise RuntimeError(
                        "Cle API ELEVENLABS_API_KEY absente : renseigne-la dans l'onglet Reglages."
                    )
                if not cfg.voice_id and not cfg.endpoint_override:
                    self.emit("log", {"msg": "Pas de Voice ID ElevenLabs : la voix de sortie sera celle par defaut du compte."})
            else:
                cfg = QwenConfig(
                    api_key=settings.get("api_key", ""),
                    workspace_id=str(settings.get("workspace_id", "")).strip(),
                    region=settings.get("region", "singapore"),
                    model=settings.get("model", "qwen3.8-livetranslate-flash-realtime"),
                    target_language=settings.get("target_language", "fr"),
                    source_language=settings.get("source_language", ""),
                    audio_output=True,
                    voice_clone=bool(settings.get("voice_clone", True)),
                    voice_clone_frequency=settings.get("voice_clone_frequency", "once"),
                    hotwords=settings.get("hotwords") or {},
                    endpoint_override=str(settings.get("endpoint_override") or ""),
                )
                session_cls = QwenSession
                if not cfg.api_key:
                    self._set_state("idle", "Cle API manquante")
                    raise RuntimeError("Cle API DASHSCOPE_API_KEY absente : renseigne-la dans l'onglet Reglages.")
                if not (cfg.workspace_id or cfg.endpoint_override):
                    self.emit("log", {"msg": "Pas de WorkspaceId : utilisation du domaine historique de la region."})

            # Boucle d'echo : si on capture et qu'on joue sur la meme sortie, la voix
            # traduite est re-capturee et re-traduite. On refuse par defaut.
            captured = source_id or devices_default_speaker_id()
            if output_id and captured and output_id == captured and not settings.get("allow_same_device"):
                self._set_state("idle", "Sortie identique a la source")
                raise RuntimeError(
                    "La sortie de la traduction est la meme que celle que tu captures : "
                    "la voix francaise serait re-capturee en boucle (echo + tokens inutiles). "
                    "Choisis un autre peripherique de sortie (casque, ecran HDMI, cable virtuel) "
                    "ou coche 'Autoriser la meme sortie' dans les reglages."
                )

            session_kwargs = dict(
                on_audio=self._on_audio,
                on_caption_fr=self._on_caption_fr,
                on_caption_src=self._on_caption_src,
                on_status=lambda s: self.emit("log", {"msg": s}),
                on_error=self._on_error,
                on_usage=self._on_usage,
                on_finished=self._on_finished,
            )
            if session_cls.__name__ == "LocalSession":
                # voix et sous-titre FR envoyes ensemble, affiches au moment de la lecture
                session_kwargs["on_audio_caption"] = self._on_audio_caption
            session = session_cls(cfg, **session_kwargs)
            self._session = session

            try:
                session.start(timeout=20.0)
            except Exception:
                self._session = None
                self._set_state("idle", "")
                raise

            # sauvegarde audio (optionnel)
            if settings.get("save_translation"):
                stamps = time.strftime("%Y%m%d_%H%M%S")
                self._save_wav = self._open_wav(dsp_dir() / f"traduction_{stamps}.wav", OUTPUT_RATE)

            self._t0 = time.time()
            self._queue = collections.deque()
            self._pending = 0.0
            self._threads = [
                threading.Thread(target=self._capture_loop, args=(source_id,), name="capture", daemon=True),
                threading.Thread(target=self._playback_loop, args=(output_id,), name="playback", daemon=True),
            ]
            for t in self._threads:
                t.start()
            self.state = "running"
            self._set_state("running", "Traduction en cours")

    # ------------------------------------------- voix / changement de streamer
    def request_voice_sample(self, seconds: float = 10.0) -> VoiceCapture:
        """Demande au thread de capture de garder les N prochaines secondes.

        Sert a cloner un nouveau streamer en cours de session : on attend que le
        nouveau locuteur parle, sans interrompre la traduction ni rouvrir le
        peripherique audio.
        """
        req = VoiceCapture(seconds)
        with self._capture_req_lock:
            if self._capture_req is not None:
                self._capture_req.cancel()
            self._capture_req = req
        return req

    def cancel_voice_capture(self) -> None:
        with self._capture_req_lock:
            req, self._capture_req = self._capture_req, None
        if req is not None:
            req.cancel()

    def _feed_voice_capture(self, samples) -> None:
        with self._capture_req_lock:
            req = self._capture_req
            if req is not None and req.done:
                self._capture_req = None
        if req is not None:
            req.feed(samples)

    def snapshot_voice(self, seconds: float = 20.0) -> np.ndarray:
        """Dernieres secondes du stream capture (16 kHz float32)."""
        return self.input_ring.snapshot(seconds)

    def set_voice(self, voice: str, reference_wav: str = "", ref_text: str = "") -> bool:
        """Change la voix de la session en cours (clone d'un autre streamer)."""
        session = self._session
        fn = getattr(session, "set_voice", None)
        if not callable(fn):
            return False
        fn(voice, reference_wav=reference_wav, ref_text=ref_text)
        return True

    def active_voice(self) -> str:
        cfg = getattr(self._session, "cfg", None)
        return str(getattr(cfg, "qwen_voice", "") or "")

    def active_reference(self) -> str:
        cfg = getattr(self._session, "cfg", None)
        return str(getattr(cfg, "reference_wav", "") or "")

    def active_ref_text(self) -> str:
        cfg = getattr(self._session, "cfg", None)
        return str(getattr(cfg, "reference_ref_text", "") or "")

    def stop(self) -> None:
        with self._lock:
            if self.state == "idle":
                return
            self.state = "stopping"
            self._set_state("stopping", "Arret en cours...")
            self._stop.set()
            self.cancel_voice_capture()
            session = self._session
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=3.0)
        if session is not None:
            session.finish(wait=8.0)
        for w in (self._save_wav, self._save_orig):
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass
        self._save_wav = None
        self._save_orig = None
        self._session = None
        self._threads = []
        self.state = "idle"
        self._set_state("idle", "")

    # --------------------------------------------------------------- capture
    def _find_microphone(self, source_id: str):
        if source_id:
            m = sc.get_microphone(id=str(source_id), include_loopback=True)
            if m is not None:
                return m
        return sc.get_microphone(id=str(sc.default_speaker().id), include_loopback=True)

    def _capture_loop(self, source_id: str) -> None:
        try:
            mic = self._find_microphone(source_id)
        except Exception as exc:
            self._on_error(f"Source audio introuvable : {exc}")
            self._stop.set()
            return
        session = self._session
        resample = dsp.resample_stream(CAPTURE_RATE, INPUT_RATE)
        guard = dsp.ClickGuard(start_at_boundary=True)
        self.emit("log", {"msg": f"Capture : {mic.name}"})
        errors = 0
        try:
            with mic.recorder(samplerate=CAPTURE_RATE, channels=1, blocksize=CAPTURE_BLOCK) as rec:
                guard.start_at_boundary = False
                while not self._stop.is_set():
                    try:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")  # "data discontinuity" : gere par ClickGuard
                            block = rec.record(numframes=CAPTURE_BLOCK).reshape(-1).astype(np.float32)
                    except Exception as exc:
                        errors += 1
                        self.emit("log", {"msg": f"Lecture audio : {exc}"})
                        if errors > 25:
                            self._on_error("Capture audio impossible (le peripherique a peut-etre change).")
                            break
                        time.sleep(0.05)
                        continue
                    block = guard.clean(block)
                    out = resample(block)
                    if out.size:
                        self.input_ring.write(out)
                        self._feed_voice_capture(out)
                    if out.size and session is not None:
                        session.send_audio(dsp.to_int16_bytes(out))
                        self.stats["input_seconds"] += out.size / INPUT_RATE
                    if self._save_orig is not None:
                        self._save_orig.writeframes(dsp.to_int16_bytes(out))
        except Exception as exc:
            self._on_error(f"Erreur de capture : {exc}")
            self._stop.set()

    # -------------------------------------------------------------- playback
    def _on_audio(self, pcm: bytes) -> None:
        self._enqueue_audio(pcm, None)

    def _on_audio_caption(self, pcm: bytes, fr: str) -> None:
        self._enqueue_audio(pcm, fr)

    def _enqueue_audio(self, pcm: bytes, caption: Optional[str]) -> None:
        if not pcm:
            return
        max_bytes = int(MAX_ITEM_SECONDS * OUTPUT_RATE) * 2
        if len(pcm) > max_bytes:
            pcm = pcm[:max_bytes]
        self.ring.write_pcm16(pcm)
        if self._save_wav is not None:
            self._save_wav.writeframes(pcm)
        dur = len(pcm) / 2 / OUTPUT_RATE
        with self._q_lock:
            q = self._queue
            if q is not None:
                q.append((pcm, caption))
                self._pending += dur
                # on ne laisse jamais plus de ~2 s de retard : sinon la voix traduite
                # derive loin derriere le streamer. On jette la voix la plus ancienne
                # (avec son sous-titre, pour qu'ils restent synchronises).
                while self._pending > MAX_PLAYBACK_LAG and len(q) > 1:
                    old_pcm, _ = q.popleft()
                    self._pending -= len(old_pcm) / 2 / OUTPUT_RATE
        self.stats["output_seconds"] += dur

    def _playback_loop(self, output_id: str) -> None:
        try:
            if output_id:
                spk = sc.get_speaker(id=str(output_id))
            else:
                spk = sc.default_speaker()
            if spk is None:
                spk = sc.default_speaker()
        except Exception as exc:
            self._on_error(f"Sortie audio introuvable ({exc}) : la page locale reste utilisable pour l'ecoute.")
            spk = None
        self.emit("log", {"msg": f"Lecture : {spk.name if spk else 'page locale seulement'}"})
        if spk is None:
            return
        try:
            with spk.player(samplerate=OUTPUT_RATE, channels=1, blocksize=2400) as player:
                while True:
                    with self._q_lock:
                        q = self._queue
                        item = q.popleft() if q else None
                        if item is not None:
                            pcm, caption = item
                            self._pending = max(0.0, self._pending - len(pcm) / 2 / OUTPUT_RATE)
                    if item is None:
                        if self._stop.is_set():
                            break
                        time.sleep(0.005)
                        continue
                    if caption is not None:
                        self._set_caption_fr(caption)
                    player.play(dsp.int16_bytes_to_float(pcm))
        except Exception as exc:
            self._on_error(f"Lecture audio impossible : {exc}. Utilise l'onglet Ecoute de la page locale.")
        finally:
            with self._q_lock:
                self._queue = None

    # -------------------------------------------------------------- callbacks
    def _on_caption_fr(self, text: str) -> None:
        if text != self._last_caption["fr"]:
            self._set_caption_fr(text)

    def _set_caption_fr(self, text: str) -> None:
        self._last_caption["fr"] = text
        self.emit("caption", {"fr": text, "src": self._last_caption["src"]})

    def _on_caption_src(self, text: str) -> None:
        if text != self._last_caption["src"]:
            self._last_caption["src"] = text
            self.emit("caption", {"fr": self._last_caption["fr"], "src": text})

    def _on_usage(self, usage: dict) -> None:
        self.stats["usage"] = usage
        self.emit("usage", usage)

    def _on_error(self, msg: str) -> None:
        self.emit("error", {"msg": msg})
        self.emit("log", {"msg": msg})

    def _on_finished(self) -> None:
        # la connexion s'est terminee cote serveur : on libre les threads
        if self.state == "running":
            self._stop.set()


def capture_reference(seconds: float = 8.0, source_id: str = "", rate: int = CAPTURE_RATE) -> np.ndarray:
    """Capture le son joue sur une sortie (loopback) pendant N secondes.

    Renvoie un tableau float32 mono a `rate` Hz : sert d'echantillon de voix
    pour cloner le streamer (Qwen3-TTS) en direct.
    """
    mic = None
    if source_id:
        try:
            mic = sc.get_microphone(id=str(source_id), include_loopback=True)
        except Exception:
            mic = None
    if mic is None:
        spk = sc.default_speaker()
        if spk is not None:
            mic = sc.get_microphone(id=str(spk.id), include_loopback=True)
    if mic is None:
        raise RuntimeError("Aucune source audio (loopback) disponible pour la capture.")
    with mic.recorder(samplerate=rate, channels=2) as rec:
        raw = rec.record(numframes=int(rate * max(1.0, float(seconds))))
    raw = np.asarray(raw, dtype=np.float32)
    mono = raw.mean(axis=1) if raw.ndim > 1 else raw
    return mono.astype(np.float32, copy=False)


def dsp_dir():
    from .config import ROOT

    d = ROOT / "enregistrements"
    d.mkdir(exist_ok=True)
    return d
