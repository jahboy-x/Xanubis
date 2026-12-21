"""Moteur local, gratuit et sans cle : reconnaissance vocale + traduction + voix.

Pipeline (100 % local, aucune cle API) :
  1. reconnaissance vocale : Phonon (Fermion, rapide, anglais) ou faster-whisper
  2. traduction            : locale via app.translate (Argos hors ligne ou deep-translator)
  3. synthese de la voix   : Qwen3-TTS local (serveur realtimetts-qwen-server, voix clonee
                             depuis 8 s du stream) si dispo, sinon XTTS v2, sinon la voix
                             Windows (SAPI), gratuite et sans installation.

Ce moteur sert de solution par defaut tant qu'aucune cle Qwen n'est fournie.
Memes callbacks que QwenSession ; aucune I/O audio ici (testable hors ligne).
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from . import dsp
from .translate import normalize_lang, translate_text

INPUT_RATE = 16000   # format recu du moteur de capture


_NVIDIA_DLL_HANDLES: list = []
_NVIDIA_DLLS_READY = False


def _enable_nvidia_dlls() -> None:
    """Ajoute les DLL CUDA installees par pip (nvidia-cublas-cu12...) au chemin.

    CTranslate2 (faster-whisper GPU) charge cublas64_12.dll dynamiquement : sans
    ce dossier dans le chemin de recherche, le modele se charge mais la premiere
    transcription echoue. Les handles de os.add_dll_directory doivent rester
    vivants pendant toute la duree du processus.
    """
    global _NVIDIA_DLLS_READY
    if _NVIDIA_DLLS_READY or os.name != "nt":
        return
    _NVIDIA_DLLS_READY = True
    try:
        import site
        import sysconfig
    except Exception:
        return
    roots: list = []
    try:
        roots.append(Path(sysconfig.get_paths().get("purelib") or ""))
    except Exception:
        pass
    try:
        for p in site.getsitepackages():
            roots.append(Path(p))
    except Exception:
        pass
    try:
        roots.append(Path(site.getusersitepackages()))
    except Exception:
        pass
    seen: set = set()
    for root in roots:
        nv = root / "nvidia"
        if not nv.is_dir():
            continue
        for sub in ("cublas", "cuda_runtime", "cuda_nvrtc", "cudnn", "cufft", "curand"):
            d = nv / sub / "bin"
            try:
                key = str(d.resolve()).lower()
            except Exception:
                key = str(d).lower()
            if d.is_dir() and key not in seen:
                seen.add(key)
                try:
                    _NVIDIA_DLL_HANDLES.append(os.add_dll_directory(str(d)))
                except Exception:
                    pass
                try:
                    os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
                except Exception:
                    pass


INPUT_RATE = 16000   # format recu du moteur de capture
OUTPUT_RATE = 24000  # PCM 16 bits mono renvoye au moteur de lecture

DEFAULT_WHISPER_MODEL = "large-v3"
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3")
DEFAULT_PHONON_MODEL = "phonon-2"    # modele anglais de Phonon (rapide, ~158 Mo)
PHONON_MODELS = ("phonon-2", "phonon-2.5-en", "phonon-2.5", "phonon-1", "phonon-1-micro")
ASR_ENGINES = ("auto", "phonon", "whisper")
TTS_ENGINES = ("auto", "qwen3tts", "xtts", "sapi")
DEFAULT_QWEN_URL = "http://127.0.0.1:18084"
DEFAULT_QWEN_VOICE = "streamer"
# Modeles Qwen3-TTS (GGUF telecharge au 1er lancement) : 1.7B = voix plus naturelle.
QWEN_MODEL_06B = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
QWEN_MODEL_17B = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
MULTILINGUAL_PHONON = ("phonon-2.5", "phonon25", "phonon-2-5")
REF_PHONON_MODEL = "phonon-2.5"          # multilingue : texte de reference dans la langue du streamer
MIN_REFERENCE_SPEECH_S = 4.0             # moins de parole propre que ca : avertir l'utilisateur
QWEN_RECHECK_S = 15.0        # intervalle de re-verification du serveur Qwen en session
FILTER_RELAX_STREAK = 20     # phrases rejectees d'affilee avant d'abaisser le seuil
FILTER_RELAX_THRESHOLD = 0.30  # seuil de secours du filtre vocal
# En dessous de cette duree, l'empreinte vocale n'est pas fiable (le modele a besoin
# d'environ 0.6 s de parole) : on ne rejette alors jamais une phrase dessus, on la laisse
# passer a la reconnaissance vocale. Sinon les segments courts (0.3 s) etaient systematiquement
# notes ~0.05 et tout etait ignore -> plus aucun sous-titre.
MIN_SCOREABLE_S = 0.60

# Latence : on garde au maximum ~4 s d'audio non transcrit et on abandonne
# une phrase si elle est deja trop vieille quand arrive son tour (reste synchro).
INPUT_QUEUE_BLOCKS = 40        # 40 x 100 ms = 4 s
MAX_SEGMENT_AGE = 12.0         # secondes : les segments peuvent durer jusqu'a 5 s
QWEN_FRENCH_TEMPO = 1.15       # voix francaise ~15 % plus rapide (hauteur gardee) : moins de retard
_FFMPEG_EXE: Optional[str] = None
SEGMENT_QUEUE_MAX = 3          # au plus 3 phrases en attente


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


# ------------------------------------------------------- serveur Qwen3-TTS local
def _qwen_get(url: str, timeout: float = 10.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _qwen_post(url: str, payload: dict, raw: bool = False, timeout: float = 180.0):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return body if raw else json.loads(body.decode("utf-8"))


def qwen_health(url: str, timeout: float = 3.0) -> bool:
    """True si le serveur Qwen3-TTS local repond et n'est pas bloque."""
    try:
        h = _qwen_get((url or DEFAULT_QWEN_URL).rstrip("/") + "/health", timeout=timeout)
        return str(h.get("status")) == "ok" and not h.get("stalled")
    except Exception:
        return False


def qwen_model_id(choice: str = "auto", device: str = "auto") -> str:
    """Modele Qwen3-TTS a charger : 1.7B (plus naturelle) sur GPU, 0.6B sur CPU."""
    c = str(choice or "auto").strip().lower()
    if c in ("base_06", "0.6b", "06"):
        return QWEN_MODEL_06B
    if c in ("base_17", "1.7b", "17"):
        return QWEN_MODEL_17B
    if c in ("", "auto", "default"):
        return QWEN_MODEL_06B if str(device or "").strip().lower() == "cpu" else QWEN_MODEL_17B
    return QWEN_MODEL_17B if "1.7" in c else QWEN_MODEL_06B


def qwen_running_model(url: str, timeout: float = 3.0) -> str:
    """Modele reellement charge par le serveur Qwen3-TTS ('' si inconnu)."""
    try:
        c = _qwen_get((url or DEFAULT_QWEN_URL).rstrip("/") + "/v1/capabilities", timeout=timeout)
        return str((c.get("model") or {}).get("model_id")
                   or (c.get("engine") or {}).get("model_id") or "")
    except Exception:
        return ""


def qwen_clone_mode(similarity: str = "auto", live: bool = False,
                    cross_lingual: bool = False) -> str:
    """Mode de clonage Qwen3-TTS : "auto" (clone complet ICL) ou "speaker_only".

    - "auto" (defaut) : timbre seul quand la voix de reference n'est pas dans la
      langue cible (direct, ou doublage d'une video etrangere) : pas d'accent
      etranger. Clone complet ICL quand la reference est deja dans la langue
      cible (timbre + intonation, voix plus ressemblante).
    - "full" : clone complet partout (ressemblance maximale, peut garder l'accent).
    - "speaker_only" : timbre seul partout (sans accent etranger).
    """
    s = str(similarity or "auto").strip().lower()
    if s in ("full", "high", "icl", "max", "complete"):
        return "auto"
    if s in ("speaker_only", "neutral", "timbre"):
        return "speaker_only"
    return "speaker_only" if (live or cross_lingual) else "auto"


def tts_text(text: str) -> str:
    """Texte propre pour la synthese : espaces normalises + ponctuation finale.

    Une phrase sans point final (fragment Whisper) donne une intonation plate :
    on ajoute un point pour une chute naturelle de la voix.
    """
    t = " ".join(str(text or "").split())
    if not t:
        return t
    if t[-1] not in ".!?…:;\"'»)]":
        t += "."
    return t


def qwen_list_voices(url: str, timeout: float = 10.0) -> list:
    try:
        return list(_qwen_get((url or DEFAULT_QWEN_URL).rstrip("/") + "/v1/audio/voices", timeout=timeout).get("voices", []))
    except Exception:
        return []


def qwen_register_voice(url: str, name: str, wav_path: str, ref_text: str = "") -> dict:
    """Envoie un echantillon WAV au serveur Qwen3-TTS pour enregistrer une voix clonee.

    Avec `ref_text` (texte prononce dans l'echantillon), le serveur utilise le clone
    complet ICL (timbre + intonation) au lieu de la seule empreinte du locuteur,
    nettement plus naturelle.
    """
    b64 = base64.b64encode(Path(wav_path).read_bytes()).decode("ascii")
    payload = {"name": name or DEFAULT_QWEN_VOICE, "wav_b64": b64}
    if ref_text and ref_text.strip():
        payload["ref_text"] = ref_text.strip()
    return _qwen_post((url or DEFAULT_QWEN_URL).rstrip("/") + "/v1/audio/voices",
                      payload, timeout=180.0)


def qwen_delete_voice(url: str, name: str, timeout: float = 15.0) -> bool:
    """Supprime une voix clonee du serveur Qwen3-TTS (True si supprimee ou absente)."""
    import urllib.parse

    if not name:
        return False
    u = (url or DEFAULT_QWEN_URL).rstrip("/") + "/v1/audio/voices/" + urllib.parse.quote(name, safe="")
    req = urllib.request.Request(u, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
        return True
    except urllib.error.HTTPError as exc:
        return exc.code == 404


def resolve_qwen_voice(cfg: "LocalConfig", on_status=None) -> bool:
    """Verifie le serveur Qwen3-TTS et (re)enregistre la voix de reference si besoin."""
    url = (cfg.qwen_url or DEFAULT_QWEN_URL).rstrip("/")
    if not qwen_health(url):
        return False
    name = cfg.qwen_voice or DEFAULT_QWEN_VOICE
    ref = (cfg.reference_wav or "").strip()
    known = [str(v.get("name")) for v in qwen_list_voices(url)]
    if ref and os.path.exists(ref) and name not in known:
        if on_status:
            on_status("Enregistrement de la voix clonee aupres du moteur Qwen...")
        qwen_register_voice(url, name, ref, ref_text=getattr(cfg, "reference_ref_text", ""))
    return True


@dataclass
class LocalConfig:
    target_language: str = "fr"
    source_language: str = ""            # "" = detection automatique
    asr_engine: str = "auto"            # auto | phonon (rapide) | whisper
    asr_model: str = DEFAULT_PHONON_MODEL  # modele Phonon (ex. phonon-2, anglais)
    whisper_model: str = DEFAULT_WHISPER_MODEL
    tts_engine: str = "auto"             # auto | qwen3tts (clonage) | xtts | sapi
    reference_wav: str = ""              # echantillon de voix (8 s du stream, clonage)
    reference_ref_text: str = ""         # texte prononce dans l'echantillon (clone complet ICL)
    qwen_url: str = DEFAULT_QWEN_URL     # serveur Qwen3-TTS local (realtimetts-qwen-server)
    qwen_voice: str = DEFAULT_QWEN_VOICE  # nom de la voix clonee cote serveur
    qwen_similarity: str = "auto"       # auto | full (clone complet) | speaker_only
    backend: str = "auto"               # moteur de traduction (argos / deeptranslator / auto)
    device: str = "auto"                 # auto | cpu | cuda
    voice_filter: bool = True            # n'accepte que la voix du streamer (ignore musique et jeu)
    voice_filter_threshold: float = 0.40  # ressemblance minimale avec la voix du streamer


class StreamSegmenter:
    """Decoupe un flux 16 kHz en segments de parole (detection d'energie + silences).

    Pur numpy, sans dependance : sert a transformer un flux continu en phrases
    transcrivibles une par une. Des phrases entieres (et non des fragments de
    0,3 s) donnent beaucoup moins d'erreurs a Phonon.

    Si threshold est None (defaut), le seuil s'adapte au bruit de fond :
    seuil = bruit * noise_factor, borne entre min_threshold et max_threshold.
    Un threshold fixe explicite garde l'ancien comportement.
    """

    def __init__(self, rate: int = INPUT_RATE, frame_ms: int = 20,
                 threshold: Optional[float] = None,
                 min_speech_s: float = 0.30, silence_hang_s: float = 0.40,
                 max_segment_s: float = 3.5, pre_roll_s: float = 0.30,
                 noise_factor: float = 1.35, min_threshold: float = 0.0045,
                 max_threshold: float = 0.03):
        self.rate = rate
        self.frame = max(1, int(rate * frame_ms / 1000))
        self.adaptive = threshold is None
        self.threshold = float(threshold) if threshold is not None else float(min_threshold)
        self.noise_factor = float(noise_factor)
        self.min_threshold = float(min_threshold)
        self.max_threshold = float(max_threshold)
        self._noise = min(self.max_threshold, self.min_threshold / self.noise_factor)
        self._noise_updates = 0
        self.min_speech = int(rate * min_speech_s)
        self.silence_hang = int(rate * silence_hang_s)
        self.max_segment = int(rate * max_segment_s)
        self.pre_roll = int(rate * pre_roll_s)
        self._carry = np.zeros(0, dtype=np.float32)
        self._pre: list[np.ndarray] = []
        self._pre_len = 0
        self._buf: list[np.ndarray] = []
        self._buf_len = 0
        self._active = False
        self._silence = 0

    def _current_threshold(self) -> float:
        if not self.adaptive:
            return self.threshold
        return min(self.max_threshold, max(self.min_threshold, self._noise * self.noise_factor))

    def push(self, samples) -> list[np.ndarray]:
        out: list[np.ndarray] = []
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        if self._carry.size:
            x = np.concatenate([self._carry, x])
        nfull = x.size // self.frame
        for k in range(nfull):
            seg = self._frame(x[k * self.frame:(k + 1) * self.frame])
            if seg is not None:
                out.append(seg)
        self._carry = x[nfull * self.frame:].copy()
        return out

    def flush(self) -> list[np.ndarray]:
        """Termine le segment en cours (fin de flux)."""
        out: list[np.ndarray] = []
        if self._active and self._buf_len >= self.min_speech:
            out.append(self._take(self._buf_len))
        self._reset()
        self._carry = np.zeros(0, dtype=np.float32)
        return out

    # ------------------------------------------------------------------ interne
    def _frame(self, frame: np.ndarray) -> Optional[np.ndarray]:
        rms = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))
        speech = rms >= self._current_threshold()
        if not self._active:
            if self.adaptive and not speech:
                # bruit de fond : moyenne glissante lente, seulement hors parole
                alpha = 0.10 if self._noise_updates < 100 else 0.03
                self._noise += alpha * (rms - self._noise)
                self._noise_updates += 1
                speech = rms >= self._current_threshold()
            self._pre.append(frame)
            self._pre_len += frame.size
            while self._pre_len > self.pre_roll and self._pre:
                old = self._pre[0]
                drop = min(old.size, self._pre_len - self.pre_roll)
                if drop >= old.size:
                    self._pre.pop(0)
                else:
                    self._pre[0] = old[drop:]
                self._pre_len -= drop
            if speech:
                self._active = True
                self._silence = 0
                self._buf = list(self._pre)
                self._buf_len = self._pre_len
                self._pre = []
                self._pre_len = 0
            return None
        self._buf.append(frame)
        self._buf_len += frame.size
        self._silence = 0 if speech else self._silence + frame.size
        if self._silence >= self.silence_hang or self._buf_len >= self.max_segment:
            keep = self._buf_len if self._buf_len >= self.max_segment else max(
                self.min_speech, self._buf_len - self._silence + int(self.rate * 0.15))
            seg = self._take(min(keep, self._buf_len))
            self._reset()
            return seg
        return None

    def _take(self, k: int) -> np.ndarray:
        data = np.concatenate(self._buf) if self._buf else np.zeros(0, dtype=np.float32)
        return data[:k].copy()

    def _reset(self) -> None:
        self._active = False
        self._buf = []
        self._buf_len = 0
        self._silence = 0


def _write_wav16(samples: np.ndarray, rate: int = INPUT_RATE) -> Path:
    """Ecrit un echantillon flottant dans un WAV PCM 16 bits mono temporaire."""
    fd, name = tempfile.mkstemp(prefix="qtl_asr_", suffix=".wav")
    os.close(fd)
    path = Path(name)
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return path


_PHONON_CACHE: dict = {}
_PHONON_CACHE_LOCK = threading.Lock()


def _speed_pcm16(pcm: bytes, rate: int = OUTPUT_RATE, tempo: float = QWEN_FRENCH_TEMPO) -> bytes:
    """Accelere legerement une synthese PCM avec ffmpeg atempo (hauteur de voix gardee).

    Renvoie l'audio d'origine si ffmpeg est absent ou en echec.
    """
    global _FFMPEG_EXE
    if not pcm or tempo <= 1.0:
        return pcm
    if _FFMPEG_EXE is None:
        try:
            _FFMPEG_EXE = shutil.which("ffmpeg") or ""
        except Exception:
            _FFMPEG_EXE = ""
    if not _FFMPEG_EXE:
        return pcm
    cmd = [_FFMPEG_EXE, "-hide_banner", "-loglevel", "error",
           "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
           "-filter:a", f"atempo={tempo:.2f}",
           "-f", "s16le", "-ar", str(rate), "-ac", "1", "pipe:1"]
    try:
        res = subprocess.run(cmd, input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = res.stdout
        if res.returncode == 0 and out and len(out) >= len(pcm) * 0.45 / tempo:
            return out
    except Exception:
        pass
    return pcm


class _PhononASR:
    """Reconnaissance vocale Phonon (Fermion Research) : rapide, tourne sur le CPU."""

    name = "phonon"

    def __init__(self, model: str, language: str, on_status, on_error):
        import fermion

        self.model = model or DEFAULT_PHONON_MODEL
        self.language = language
        with _PHONON_CACHE_LOCK:
            speech = _PHONON_CACHE.get(self.model)
            if speech is None:
                on_status(f"Chargement du modele Phonon '{self.model}' "
                          "(telecharge a la toute premiere fois seulement, puis utilise depuis le cache)...")
                speech = fermion.load_speech(self.model)
                _PHONON_CACHE[self.model] = speech
            else:
                on_status(f"Modele Phonon '{self.model}' deja en memoire : reutilise.")
        self.speech = speech

    def transcribe(self, samples: np.ndarray):
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        fn = getattr(self.speech, "transcribe_array", None)
        res = None
        if fn is not None:
            try:
                res = fn(x)
            except Exception:
                res = None
        if res is None:
            path = _write_wav16(x)
            try:
                res = self.speech.transcribe(str(path))
            finally:
                try:
                    path.unlink()
                except OSError:
                    pass
        text = res[0] if isinstance(res, (tuple, list)) else res
        text = str(text or "").strip()
        if self.language:
            lang = self.language
        elif self.model in MULTILINGUAL_PHONON:
            lang = ""          # detection automatique
        else:
            lang = "en"        # modeles anglophones de Phonon
        return text, lang


class _WhisperASR:
    """Reconnaissance vocale faster-whisper (multilingue, local)."""

    name = "whisper"

    def __init__(self, model: str, device: str, language: str, on_status, on_error):
        from faster_whisper import WhisperModel

        self._model_name = model
        self.language = language
        device = device or "auto"
        prefer = "cuda" if device == "auto" else device
        # int8_float16 : ~2x plus rapide et ~2x moins de VRAM que float16 pour
        # large-v3, avec une perte de precision negligeable (temps reel).
        compute = "int8_float16" if prefer == "cuda" else "int8"
        if prefer == "cuda":
            _enable_nvidia_dlls()
        try:
            on_status(f"Chargement du modele Whisper '{model}' ({prefer})...")
            self.model = WhisperModel(model, device=prefer, compute_type=compute)
        except Exception as exc:
            if prefer == "cpu":
                raise
            on_status(f"GPU indisponible ({exc}) : bascule sur le processeur.")
            self.model = WhisperModel(model, device="cpu", compute_type="int8")

    def transcribe(self, samples: np.ndarray):
        try:
            segments, info = self.model.transcribe(
                samples, language=(self.language or None),
                beam_size=1, vad_filter=False, condition_on_previous_text=False)
        except Exception as exc:
            msg = str(exc).lower()
            if "cublas" in msg or "cuda" in msg:
                try:
                    from faster_whisper import WhisperModel
                    self.model = WhisperModel(self._model_name, device="cpu", compute_type="int8")
                except Exception:
                    raise exc
                segments, info = self.model.transcribe(
                    samples, language=(self.language or None),
                    beam_size=1, vad_filter=False, condition_on_previous_text=False)
            else:
                raise
        text = " ".join(s.text.strip() for s in segments).strip()
        return text, str(getattr(info, "language", None) or self.language or "")


def transcribe_reference(wav_path: str, model: str = REF_PHONON_MODEL) -> str:
    """Transcrit un echantillon de voix (texte de reference pour le clone complet).

    Utilise Phonon-2.5 (multilingue, detection automatique de la langue) pour que
    le texte soit dans la langue du streamer, pas forcement en anglais. Repli sur
    le modele Phonon configure si besoin. Renvoie "" si la transcription echoue.
    """
    try:
        import fermion
    except Exception:
        return ""
    res = None
    for m in (model, DEFAULT_PHONON_MODEL):
        if not m:
            continue
        try:
            with _PHONON_CACHE_LOCK:
                speech = _PHONON_CACHE.get(m)
                if speech is None:
                    speech = fermion.load_speech(m)
                    _PHONON_CACHE[m] = speech
            res = speech.transcribe(str(wav_path))
            break
        except Exception:
            continue
    if res is None:
        return ""
    text = res[0] if isinstance(res, (tuple, list)) else res
    return str(text or "").strip()


def clean_reference_speech(mono: np.ndarray, rate: int = INPUT_RATE,
                           max_s: float = 10.0, pad_s: float = 0.10,
                           merge_gap_s: float = 0.30) -> np.ndarray:
    """Ne garde que les parties parlees d'un echantillon de voix.

    Retire les silences, le bruit de fond et la musique faibles : la voix clonee
    n'apprend plus le bruit autour des phrases. Renvoie l'echantillon d'origine
    si aucune partie parlee n'est detectee.
    """
    x = np.asarray(mono, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return x
    frame = max(1, int(rate * 0.02))
    n = x.size // frame
    if n < 5:
        return x
    frames = x[:n * frame].reshape(n, frame)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    peak = float(rms.max())
    if peak <= 1e-5:
        return x
    noise = float(np.percentile(rms, 20))
    threshold = max(noise * 1.8, peak * 0.18)
    active = rms >= threshold
    idx = np.flatnonzero(active)
    if idx.size == 0:
        return x
    max_gap = max(1, int(merge_gap_s / 0.02))
    spans = []
    start = prev = int(idx[0])
    for i in idx[1:]:
        i = int(i)
        if i - prev - 1 <= max_gap:
            prev = i
            continue
        spans.append((start, prev))
        start = prev = i
    spans.append((start, prev))
    pad = int(pad_s / 0.02)
    max_frames = int(max_s / 0.02)
    parts = []
    total = 0
    for a, b in spans:
        a = max(0, a - pad)
        b = min(n, b + pad + 1)
        if total + (b - a) > max_frames:
            b = a + max(0, max_frames - total)
        if b > a:
            parts.append(x[a * frame:b * frame])
            total += b - a
        if total >= max_frames:
            break
    if total * 0.02 < 0.4:
        return x
    return np.concatenate(parts).astype(np.float32)


class LocalSession:
    """Session de traduction 100 % locale (meme interface que QwenSession)."""

    def __init__(
        self,
        cfg: LocalConfig,
        on_audio: Optional[Callable[[bytes], None]] = None,
        on_audio_caption: Optional[Callable[[bytes, str], None]] = None,
        on_caption_fr: Optional[Callable[[str], None]] = None,
        on_caption_src: Optional[Callable[[str], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_usage: Optional[Callable[[dict], None]] = None,
        on_finished: Optional[Callable[[], None]] = None,
    ):
        self.cfg = cfg
        self.on_audio = on_audio or (lambda b: None)
        self.on_audio_caption = on_audio_caption
        self.on_caption_fr = on_caption_fr or (lambda s: None)
        self.on_caption_src = on_caption_src or (lambda s: None)
        self.on_status = on_status or (lambda s: None)
        self.on_error = on_error or (lambda s: None)
        self.on_usage = on_usage or (lambda u: None)
        self.on_finished = on_finished or (lambda: None)

        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._closed = threading.Event()
        self._finished = threading.Event()
        self._audio: queue.Queue = queue.Queue(maxsize=INPUT_QUEUE_BLOCKS)
        self._segments: queue.Queue = queue.Queue(maxsize=SEGMENT_QUEUE_MAX)
        self._asr: Optional[threading.Thread] = None
        self._worker: Optional[threading.Thread] = None
        self._tts = None
        self._tts_kind = ""
        self._voice_lock = threading.Lock()
        self._voiceprint = None
        self._ignored = 0
        self._ignored_streak = 0
        self._best_score = 0.0
        self._filter_relaxed = False
        self._filter_hint = False
        self._tts_fallback = False
        self._qwen_recheck = 0.0
        self._qwen_voice_ready = False
        self._finished_emitted = False
        self.usage: dict = {}

    # ------------------------------------------------------------- cycle de vie
    def start(self, timeout: float = 20.0) -> None:
        want = (self.cfg.asr_engine or "auto").lower()
        if want == "auto":
            want = "phonon" if has_module("fermion") else "whisper"
        if want == "phonon" and not has_module("fermion"):
            raise RuntimeError(
                "Moteur Phonon non installe : "
                "pip install fermion-research safetensors soundfile scipy zstandard"
            )
        if want == "whisper" and not has_module("faster_whisper"):
            raise RuntimeError("Reconnaissance Whisper manquante : pip install faster-whisper")
        from .translate import available_backends

        if not available_backends():
            raise RuntimeError(
                "Aucun moteur de traduction locale installe. Installe-en un puis relance : "
                "pip install argostranslate  (hors ligne)  ou  pip install deep-translator"
            )
        self.on_status("Moteur local : chargement de la reconnaissance vocale...")
        self._asr = threading.Thread(target=self._asr_loop, name="local-asr", daemon=True)
        self._worker = threading.Thread(target=self._work_loop, name="local-tts", daemon=True)
        self._asr.start()
        self._worker.start()
        self._ready.set()

    @property
    def is_running(self) -> bool:
        return self._ready.is_set() and not self._stopping.is_set() and not self._closed.is_set()

    def send_audio(self, pcm16: bytes) -> None:
        if not self.is_running or not pcm16:
            return
        try:
            self._audio.put_nowait(dsp.int16_bytes_to_float(pcm16))
        except queue.Full:
            # file pleine : on jette le plus ancien pour rester au plus pres du direct
            try:
                self._audio.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio.put_nowait(dsp.int16_bytes_to_float(pcm16))
            except queue.Full:
                pass

    def wait_finished(self, timeout: float = 8.0) -> None:
        self._finished.wait(timeout)

    def finish(self, wait: float = 8.0) -> None:
        if self._closed.is_set():
            return
        self._stopping.set()
        if self._asr is not None and self._asr.is_alive():
            self._asr.join(timeout=wait)
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=wait)
        self.close()

    def close(self) -> None:
        self._stopping.set()
        self._ready.clear()
        self._closed.set()
        current = threading.current_thread()
        for t in (self._asr, self._worker):
            if t is not None and t.is_alive() and t is not current:
                t.join(timeout=2.0)
        self._finished.set()
        if not self._finished_emitted:
            self._finished_emitted = True
            self.on_finished()

    # ------------------------------------------------------ reconnaissance vocale
    def _asr_loop(self) -> None:
        backend = self._load_asr()
        if backend is None:
            self._ready.clear()
            self._closed.set()
            self._finished.set()
            return
        self.on_status(f"Reconnaissance vocale prete ({backend.name}).")
        # prechauffe la traduction : le premier appel Argos charge le modele (~5 s)
        # et ferait sinon prendre du retard a la premiere phrase.
        try:
            translate_text("Hello", source="en", target=self.cfg.target_language,
                           backend=self.cfg.backend)
        except Exception:
            pass
        self._load_voiceprint()
        seg = StreamSegmenter()
        while not self._stopping.is_set():
            try:
                chunk = self._audio.get(timeout=0.2)
            except queue.Empty:
                continue
            for s in seg.push(chunk):
                self._transcribe(backend, s)
        # vidange des derniers paquets recus puis du segment en cours
        while True:
            try:
                chunk = self._audio.get_nowait()
            except queue.Empty:
                break
            for s in seg.push(chunk):
                self._transcribe(backend, s)
        for s in seg.flush():
            self._transcribe(backend, s)
        self._segments.put(None)  # sentinelle : fin de file pour le synthetiseur

    def _load_asr(self):
        want = (self.cfg.asr_engine or "auto").lower()
        if want == "auto":
            want = "phonon" if has_module("fermion") else "whisper"
        if want == "phonon":
            try:
                return _PhononASR(self.cfg.asr_model, self.cfg.source_language,
                                  self.on_status, self.on_error)
            except Exception as exc:
                self.on_error(f"Chargement de Phonon impossible : {exc}")
                return None
        try:
            return _WhisperASR(self.cfg.whisper_model, self.cfg.device,
                               self.cfg.source_language, self.on_status, self.on_error)
        except Exception as exc:
            self.on_error(f"Chargement de Whisper impossible : {exc}")
            return None

    def _load_voiceprint(self) -> None:
        """Charge l'empreinte de la voix du streamer (filtre musique / autres voix)."""
        if not self.cfg.voice_filter:
            self.on_status("Filtrage des voix desactive.")
            return
        ref = (self.cfg.reference_wav or "").strip()
        if not ref or not os.path.exists(ref):
            self.on_status("Filtrage des voix inactif : aucun echantillon du streamer.")
            return
        try:
            from .voiceprint import load_voiceprint
            vp = load_voiceprint(ref, self.cfg.voice_filter_threshold)
        except Exception as exc:
            self._voiceprint = None
            self.on_error(f"Filtrage des voix impossible : {exc}")
            return
        if vp is None:
            self.on_status("Filtrage des voix inactif : echantillon du streamer inutilisable.")
            return
        self._voiceprint = vp
        self.on_status(
            "Filtrage des voix actif : seule la voix du streamer est traduite "
            f"(musique et dialogues du jeu ignores, seuil {vp.threshold:.2f}).")

    def _transcribe(self, backend, samples: np.ndarray) -> None:
        if samples.size < int(INPUT_RATE * 0.2):
            return
        vp = self._voiceprint
        # Le filtre vocal n'est fiable que sur un extrait assez long (>= ~0.6 s). En dessous,
        # l'embedding est du bruit et la phrase serait rejetees a tort : on la laisse passer.
        scoreable = samples.size >= int(INPUT_RATE * MIN_SCOREABLE_S)
        if vp is not None and scoreable:
            try:
                score = vp.score(samples)
            except Exception:
                score = None
            if score is not None:
                self._best_score = max(self._best_score, score)
            if score is None or score < vp.threshold:
                self._ignored += 1
                self._ignored_streak += 1
                if self._ignored <= 3 or self._ignored % 25 == 0:
                    shown = "?" if score is None else f"{score:.2f}"
                    self.on_status(f"Phrase ignoree : musique ou autre voix (score {shown}).")
                self._check_voice_filter(vp)
                return
            self._ignored_streak = 0
        try:
            text, lang = backend.transcribe(samples)
        except Exception as exc:
            self.on_error(f"Reconnaissance vocale impossible : {exc}")
            return
        text = (text or "").strip()
        if not text:
            return
        self.on_caption_src(text)
        item = (text, str(lang or self.cfg.source_language or ""), time.monotonic())
        try:
            self._segments.put_nowait(item)
        except queue.Full:
            # trop de phrases en attente : on abandonne la plus ancienne
            try:
                self._segments.get_nowait()
            except queue.Empty:
                pass
            try:
                self._segments.put_nowait(item)
            except queue.Full:
                pass

    def _check_voice_filter(self, vp) -> None:
        """Si TOUT est rejete depuis le demarrage, le seuil est sans doute trop haut
        (ou la capture de voix mauvaise) : on l'abaisse une fois et on explique."""
        if self._ignored_streak < FILTER_RELAX_STREAK:
            return
        if not self._filter_relaxed and vp.threshold > FILTER_RELAX_THRESHOLD:
            vp.threshold = FILTER_RELAX_THRESHOLD
            self._filter_relaxed = True
            self.on_status(
                "Filtre vocal : aucune phrase acceptee depuis le demarrage — seuil abaisse "
                f"automatiquement a {FILTER_RELAX_THRESHOLD:.2f} pour ne pas tout couper.")
        if not self._filter_hint:
            self._filter_hint = True
            self.on_status(
                "Filtre vocal : aucune voix du streamer reconnue depuis le demarrage "
                f"(meilleur score {self._best_score:.2f}, seuil {vp.threshold:.2f}). "
                "Si le streamer parle bien : verifie que la capture ecoute le bon peripherique "
                "audio, refais une capture de 8 s pendant qu'il parle, ou ajuste le filtre "
                "dans les reglages.")

    # ------------------------------------------- changement de voix a chaud
    def set_voice(self, voice: str, reference_wav: str = "", ref_text: str = "") -> None:
        """Bascule la session en cours sur la voix clonee d'un autre streamer.

        Appelee quand le nom change dans l'interface : la prochaine phrase est
        dite avec la nouvelle voix, les phrases de l'ancien streamer en attente
        sont abandonnees, et le filtre vocal suit le nouvel echantillon.
        """
        voice = str(voice or "").strip()
        if not voice:
            return
        ref = str(reference_wav or "").strip()
        with self._voice_lock:
            self.cfg.qwen_voice = voice
            if ref:
                self.cfg.reference_wav = ref
            # toujours remplacer le texte de reference : sinon celui de l'ancien
            # streamer resterait et fausserait le clone du nouveau
            self.cfg.reference_ref_text = str(ref_text or "")
            self._qwen_voice_ready = False
            self._tts_kind = ""
            self._tts_fallback = False
            for q in (self._audio, self._segments):
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
        if self.cfg.voice_filter:
            self._voiceprint = None
            if ref:
                threading.Thread(target=self._reload_voiceprint, args=(ref,),
                                 name="local-vp", daemon=True).start()
        self.on_status(f"Changement de voix : clone '{voice}' active.")

    def _reload_voiceprint(self, reference_wav: str) -> None:
        """Recharge l'empreinte vocale apres un changement de streamer."""
        try:
            from .voiceprint import load_voiceprint
            vp = load_voiceprint(reference_wav, self.cfg.voice_filter_threshold)
        except Exception as exc:
            self.on_error(f"Filtrage des voix impossible : {exc}")
            return
        if vp is None:
            self.on_status("Filtrage des voix inactif : echantillon du nouveau streamer inutilisable.")
            return
        self._voiceprint = vp
        self.on_status(
            "Filtrage des voix actif : seule la voix du nouveau streamer est traduite "
            f"(seuil {vp.threshold:.2f}).")

    # ---------------------------------------------------- traduction + synthese
    def _work_loop(self) -> None:
        while True:
            if self._stopping.is_set() and self._segments.empty():
                break
            try:
                item = self._segments.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:  # sentinelle
                break
            text, lang, ts = item
            # la phrase est deja trop en retard : on l'abandonne pour rester synchro
            if time.monotonic() - ts > MAX_SEGMENT_AGE:
                continue
            try:
                fr = translate_text(text, source=lang, target=self.cfg.target_language,
                                    backend=self.cfg.backend)
            except Exception as exc:
                self.on_error(f"Traduction impossible : {exc}")
                continue
            if not fr:
                continue
            # la phrase a pris trop de retard pendant la traduction : on l'abandonne
            if time.monotonic() - ts > MAX_SEGMENT_AGE:
                continue
            try:
                pcm = self._synth(fr)
            except Exception as exc:
                self.on_error(f"Synthese locale impossible : {exc}")
                continue
            if not pcm:
                continue
            # la synthese a pris trop de temps : la phrase est perimee, on l'abandonne
            if time.monotonic() - ts > MAX_SEGMENT_AGE:
                continue
            # le sous-titre FR part avec la voix (meme instant) pour rester synchro
            if self.on_audio_caption is not None:
                self.on_audio_caption(pcm, fr)
            else:
                self.on_audio(pcm)
                self.on_caption_fr(fr)

    def _resolve_tts(self) -> str:
        if self._tts_kind:
            return self._tts_kind
        want = (self.cfg.tts_engine or "auto").lower()
        have_xtts = has_module("TTS")
        have_qwen = qwen_health(self.cfg.qwen_url)
        if want == "qwen3tts":
            if not have_qwen:
                raise RuntimeError(
                    "Serveur Qwen3-TTS injoignable sur "
                    f"{self.cfg.qwen_url or DEFAULT_QWEN_URL}. Lance-le puis reessaie : "
                    "realtimetts-qwen-server --device gpu --clone-mode auto --port 18084"
                )
            self._tts_kind = "qwen"
        elif want == "xtts":
            if not have_xtts:
                raise RuntimeError("XTTS (Coqui) non installe : pip install TTS")
            if not self.cfg.reference_wav:
                raise RuntimeError("XTTS necessite un echantillon de voix (champ Echantillon de voix).")
            self._tts_kind = "xtts"
        elif want == "sapi":
            if os.name != "nt":
                raise RuntimeError("La voix Windows (SAPI) n'est disponible que sous Windows.")
            self._tts_kind = "sapi"
        else:  # auto : clonage Qwen si dispo, sinon XTTS, sinon voix Windows
            if have_qwen:
                self._tts_kind = "qwen"
            elif have_xtts and self.cfg.reference_wav:
                self._tts_kind = "xtts"
            else:
                self._tts_kind = "sapi"
                # le serveur Qwen demarre en arriere-plan (~30 s) : on reverra
                # s'il devient disponible pendant la session (_maybe_upgrade_qwen)
                self._tts_fallback = True
        return self._tts_kind

    def _maybe_upgrade_qwen(self) -> None:
        """Bascule vers la voix clonee des que le serveur Qwen3-TTS devient pret,
        sans obliger de relancer la traduction."""
        now = time.monotonic()
        if now - self._qwen_recheck < QWEN_RECHECK_S:
            return
        self._qwen_recheck = now
        url = (self.cfg.qwen_url or DEFAULT_QWEN_URL).rstrip("/")
        if not qwen_health(url):
            return
        if not resolve_qwen_voice(self.cfg):
            return
        name = self.cfg.qwen_voice or DEFAULT_QWEN_VOICE
        known = [str(v.get("name")) for v in qwen_list_voices(url)]
        if name not in known:
            return
        self._tts_kind = "qwen"
        self._tts_fallback = False
        self._qwen_voice_ready = True
        self.on_status(f"Serveur Qwen3-TTS pret : voix clonee '{name}' activee en cours de session.")

    def _synth(self, text: str) -> bytes:
        if self._tts_fallback:
            self._maybe_upgrade_qwen()
        kind = self._resolve_tts()
        if kind == "qwen":
            return self._synth_qwen(text)
        if kind == "xtts":
            return self._synth_xtts(text)
        return self._synth_sapi(text)

    def _synth_qwen(self, text: str) -> bytes:
        """Synthese via le serveur Qwen3-TTS local (voix clonee, 24 kHz mono s16le)."""
        url = (self.cfg.qwen_url or DEFAULT_QWEN_URL).rstrip("/")
        if not self._qwen_voice_ready:
            if not resolve_qwen_voice(self.cfg, on_status=self.on_status):
                raise RuntimeError(
                    f"Serveur Qwen3-TTS injoignable sur {url}. Lance-le : "
                    "realtimetts-qwen-server --device gpu --clone-mode auto --port 18084"
                )
            name = self.cfg.qwen_voice or DEFAULT_QWEN_VOICE
            known = [str(v.get("name")) for v in qwen_list_voices(url)]
            if name not in known:
                raise RuntimeError(
                    "Aucune voix clonee enregistree. Clique sur « Capter 8 s du stream » dans les Reglages "
                    "pendant que le streamer parle, puis relance la traduction."
                )
            self._qwen_voice_ready = True
            self.on_status(f"Voix clonee '{name}' active (Qwen3-TTS).")
        # duree attendue ~ 0,09 s par caractere ; le serveur Qwen derive parfois et
        # genere plusieurs minutes pour une phrase. On borne les tokens generes.
        clean = tts_text(text)
        lang = normalize_lang(self.cfg.target_language) or "fr"
        expected_s = max(1.2, len(clean) * 0.09 + 0.8)
        max_tokens = int(expected_s * 12.5) + 8
        # Mode de clonage selon le reglage "Ressemblance de la voix" : en direct,
        # "speaker_only" par defaut (timbre seul, pas d'accent etranger) car la
        # reference du streamer est souvent en anglais ; "full" force le clone
        # complet ICL (timbre + intonation, plus ressemblant).
        # temperature/top_p/top_k/repetition_penalty = reglages recommandes Qwen3-TTS.
        payload = {"input": clean, "voice": self.cfg.qwen_voice or DEFAULT_QWEN_VOICE,
                   "response_format": "pcm", "language": lang,
                   "clone_mode": qwen_clone_mode(self.cfg.qwen_similarity, live=True),
                   "temperature": 0.9, "top_p": 0.95, "top_k": 50,
                   "repetition_penalty": 1.05,
                   "max_new_tokens": max_tokens}
        # Qwen renvoie parfois un audio muet (502) : une nouvelle tentative suffit.
        # En francais, la voix est legerement acceleree (atempo) pour reduire le retard.
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                pcm = _qwen_post(url + "/v1/audio/speech", payload, raw=True, timeout=60.0)
                if not pcm:
                    raise RuntimeError("audio vide renvoye par Qwen")
                if lang == "fr":
                    pcm = _speed_pcm16(pcm)
                return pcm
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.12)
        raise last_exc  # type: ignore[misc]

    def _synth_xtts(self, text: str) -> bytes:
        from TTS.api import TTS

        if self._tts is None:
            self.on_status("Chargement du modele de voix XTTS (clonage)...")
            self._tts = TTS("tts_models/multilingual/multi-dataset/xtts_v2")
            if (self.cfg.device or "auto") == "cuda":
                try:
                    self._tts.to("cuda")
                except Exception:
                    pass
        lang = normalize_lang(self.cfg.target_language) or "fr"
        wav = self._tts.tts(text=text, speaker_wav=self.cfg.reference_wav, language=lang)
        return _floats_to_pcm16(np.asarray(wav, dtype=np.float32))

    def _synth_sapi(self, text: str) -> bytes:
        lang = normalize_lang(self.cfg.target_language) or "fr"
        script = (
            "Add-Type -AssemblyName System.Speech;"
            "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            "$t=$env:LANG;"
            "foreach($v in $s.GetInstalledVoices()){"
            "if($v.VoiceInfo.Culture.TwoLetterISOLanguageName -eq $t){$s.SelectVoice($v.VoiceInfo.Name);break}};"
            "$s.SetOutputToWaveFile($env:OUTWAV);"
            "$s.Speak([System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:TXT64)));"
            "$s.Dispose();"
        )
        tmp = Path(tempfile.mkdtemp(prefix="qtl_sapi_"))
        out = tmp / "voice.wav"
        env = dict(os.environ)
        env["OUTWAV"] = str(out)
        env["TXT64"] = base64.b64encode(text.encode("utf-8")).decode("ascii")
        env["LANG"] = lang
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        exe = "powershell"
        try:
            res = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-Command", script],
                env=env, timeout=30, creationflags=flags,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            raise RuntimeError("PowerShell introuvable : la voix Windows est indisponible.")
        if res.returncode != 0 or not out.exists():
            detail = (res.stderr or b"").decode("utf-8", "ignore").strip()
            raise RuntimeError(f"Voix Windows en echec : {detail or 'aucune sortie audio'}")
        with wave.open(str(out), "rb") as w:
            rate = w.getframerate()
            frames = w.readframes(w.getnframes())
        shutil.rmtree(tmp, ignore_errors=True)
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        if rate != OUTPUT_RATE and samples.size:
            rs = dsp.resample_stream(rate, OUTPUT_RATE)
            samples = rs(samples)
        return _floats_to_pcm16(samples)


def _floats_to_pcm16(samples: np.ndarray) -> bytes:
    """Convertit des echantillons flottants en PCM 16 bits mono."""
    if samples is None or samples.size == 0:
        return b""
    clipped = np.clip(samples, -1.0, 1.0)
    return (clipped * 32767.0).astype("<i2").tobytes()
