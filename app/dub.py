"""Doublage multi-voix d'une video (ou d'un audio) en arriere-plan.

Pipeline hors ligne (sans cle API) :
  1. extraction de l'audio (ffmpeg -> 16 kHz mono)
  2. ecoute / transcription de toutes les paroles (faster-whisper, VAD)
  3. diarisation : regroupement des phrases par locuteur (empreinte vocale
     WeSpeaker deja utilisee par le filtre vocal)
  4. traduction de chaque replique (Index-Translate / Argos / fournisseur choisi)
  5. clonage de CHAQUE voix aupres du serveur Qwen3-TTS local (ICL : timbre +
     texte de reference) puis synthese de la VF avec la voix de chaque locuteur,
     calage sur la timeline d'origine
  6. mixage -> dub.wav, sous-titres .vtt (FR + original), remux dans un fichier
     video lisible par le lecteur integre.

Avec une cle DashScope (DASHSCOPE_API_KEY), le doublage passe par Qwen / Alibaba
LiveTranslate en mode clonage multi-voix (voice_clone_frequency = "always") ; en
cas d'echec du cloud, le pipeline local prend le relais.

Le module est source-agnostique (video, audio, film, podcast, cours...) et
expose des fonctions pures testables hors ligne.
"""
from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from . import config, dsp
from .config import ROOT
from .translate import normalize_lang

INPUT_RATE = 16000
OUTPUT_RATE = 24000       # Qwen3-TTS + Qwen / Alibaba LiveTranslate renvoient du PCM 24 kHz mono
DUB_DIR = ROOT / "enregistrements" / "doublages"
UPLOAD_DIR = DUB_DIR / "uploads"
MAX_UPLOAD_BYTES = 16 * 1024 * 1024 * 1024
MAX_SPEAKERS = 8
DIARIZE_THRESHOLD = 0.45  # similarite cosinus minimale pour un meme locuteur
# (meme voix : ~0.45-0.90 selon la longueur des repliques ; voix differentes : ~0.0-0.20)
QWEN_DUB_RATE = 2.0       # vitesse d'envoi vers Qwen / Alibaba LiveTranslate (2x temps reel)
MAX_SEGMENT_FIT_TEMPO = 1.35
# Separation voix/ambiance (Demucs, processeur) : seulement pour les videos
# courtes. Au-dela, elle prendrait des dizaines de minutes (film) : on la saute.
SEP_MAX_S = 480.0
RAW_BED_GAIN = 0.85      # audio d'origine (avec voix) sous la VF hors repliques
RAW_DUCK_GAIN = 0.12     # ... et pendant les repliques (voix d'origine tres baissees)
DEMUCS_BED_GAIN = 0.80   # musique/effets d'origine (Demucs) sous la VF hors repliques
DEMUCS_DUCK_GAIN = 0.40  # ... et pendant les repliques VF (baisse legerement l'ambiance)
WHISPER_BATCH_SIZE = 16   # extraits decodes en parallele sur le GPU

ALLOWED_EXTS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".flv", ".ts", ".m2ts",
    ".mpg", ".mpeg", ".wmv", ".3gp", ".ogv",
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma",
}

STEP_DEFS = [
    ("extract", "Extraction de l'audio"),
    ("asr", "Écoute et transcription de toutes les voix"),
    ("diarize", "Reconnaissance des différents locuteurs"),
    ("translate", "Traduction des répliques"),
    ("synth", "Clonage des voix et synthèse de la VF"),
    ("mux", "Montage du lecteur vidéo (VF + sous-titres)"),
    ("lipsync", "Synchronisation labiale (lip-sync)"),
    ("done", "Prêt à regarder"),
]

ENGINE_LABELS = {
    "local": "Qwen3-TTS local — clone multi-voix (sans clé)",
    "qwen_live": "Qwen / Alibaba LiveTranslate (DashScope) — clonage multi-voix",
}


class DubCancelled(Exception):
    """Le doublage a ete annule par l'utilisateur."""


# --------------------------------------------------------------- utilitaires
def _check(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise DubCancelled()


def _ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError(
            "ffmpeg introuvable dans le PATH : installe-le (winget install Gyan.FFmpeg) "
            "pour doubler des vidéos."
        )
    return exe


def _ffprobe_exe() -> str:
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError("ffprobe introuvable dans le PATH (installe ffmpeg).")
    return exe


def probe_media(path) -> dict:
    """Duree + presence de pistes video/audio via ffprobe (best effort)."""
    info = {"duration": 0.0, "has_video": False, "has_audio": False}
    try:
        res = subprocess.run(
            [_ffprobe_exe(), "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if res.returncode != 0:
            return info
        data = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
    except Exception:
        return info
    fmt = data.get("format") or {}
    try:
        info["duration"] = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info["duration"] = 0.0
    for st in data.get("streams") or []:
        ctype = str(st.get("codec_type") or "")
        disp = st.get("disposition") or {}
        if ctype == "video" and not int(disp.get("attached_pic") or 0):
            info["has_video"] = True
        elif ctype == "audio":
            info["has_audio"] = True
        if not info["duration"]:
            try:
                info["duration"] = max(info["duration"], float(st.get("duration") or 0.0))
            except (TypeError, ValueError):
                pass
    return info


def extract_audio(path, wav_out, cancel=None) -> np.ndarray:
    """Extrait la piste audio en WAV 16 kHz mono et renvoie les echantillons float32."""
    _check(cancel)
    Path(wav_out).parent.mkdir(parents=True, exist_ok=True)
    cmd = [_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(path), "-vn", "-ac", "1", "-ar", str(INPUT_RATE),
           "-c:a", "pcm_s16le", str(wav_out)]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         timeout=7200,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if res.returncode != 0 or not Path(wav_out).exists():
        detail = res.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"Extraction audio impossible : {detail or 'ffmpeg a échoué'}")
    with wave.open(str(wav_out), "rb") as w:
        rate = w.getframerate()
        raw = w.readframes(w.getnframes())
    if rate != INPUT_RATE:
        raise RuntimeError(f"Fréquence audio inattendue ({rate} Hz au lieu de {INPUT_RATE}).")
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def write_wav16(path, samples, rate: int = INPUT_RATE) -> Path:
    """Ecrit des echantillons float32 mono en WAV PCM 16 bits."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    x = np.clip(x, -1.0, 1.0)
    pcm = (x * 32767.0).astype("<i2").tobytes()
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(pcm)
    return out


def normalize_peak(samples, target: float = 0.8) -> np.ndarray:
    x = np.asarray(samples, dtype=np.float32).reshape(-1).copy()
    if x.size == 0:
        return x
    peak = float(np.max(np.abs(x)))
    if peak > 1e-4:
        x = np.clip(x * (float(target) / peak), -1.0, 1.0).astype(np.float32)
    return x


def safe_upload_name(name: str) -> tuple[str, str]:
    """(nom lisible, extension) d'un fichier importe ; leve si extension refusee."""
    base = Path(str(name or "video")).name
    base = base.replace("\x00", "").strip() or "video"
    ext = Path(base).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(
            f"Format non pris en charge ({ext or 'sans extension'}). "
            "Formats acceptés : vidéo (mp4, mkv, webm, mov…) ou audio (mp3, wav, m4a…)."
        )
    return base, ext


def new_upload_path(root: Path, original_name: str) -> tuple[Path, str]:
    """Chemin de stockage d'un nouvel import (jeton de fichier + nom lisible)."""
    base, ext = safe_upload_name(original_name)
    d = Path(root) / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    token = f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}{ext}"
    return d / token, base


def is_url(text: str) -> bool:
    """True si le texte est une adresse http(s) exploitable."""
    return bool(re.match(r"^https?://[^\s]+$", str(text or "").strip(), re.IGNORECASE))


def ytdlp_command() -> Optional[list[str]]:
    """Commande yt-dlp disponible (executable sur le PATH, sinon module Python)."""
    exe = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if exe:
        return [exe]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        return None


def download_url(url: str, root: Path, cancel=None,
                 progress: Optional[Callable[[str], None]] = None) -> tuple[Path, str]:
    """Telecharge une video/audio depuis une URL (YouTube, Dailymotion, lien direct...).

    Renvoie (chemin du fichier importe, nom lisible). Le fichier arrive dans
    <root>/uploads comme un import classique, puis le doublage se lance dessus.
    """
    url = str(url or "").strip()
    if not is_url(url):
        raise ValueError("Adresse invalide : indique une URL http(s) complète "
                         "(ex. https://www.youtube.com/watch?v=…).")
    cmd0 = ytdlp_command()
    if not cmd0:
        raise RuntimeError("yt-dlp n'est pas installé : impossible de télécharger depuis une URL.")
    uploads = Path(root) / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    fmt_large = ("bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]"
                 "/bv*[height<=1080]+ba/b[height<=1080]/b")
    fmt_secours = "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b"
    # Plusieurs methodes : le site refuse parfois la 1re (HTTP 403, « bot »...).
    essais = [
        ("standard", fmt_large, []),
        ("format de secours, IPv4", fmt_secours,
         ["--force-ipv4", "--retries", "5", "--fragment-retries", "5"]),
        ("cookies Firefox", fmt_secours, ["--cookies-from-browser", "firefox"]),
        ("cookies Chrome", fmt_secours, ["--cookies-from-browser", "chrome"]),
        ("cookies Edge", fmt_secours, ["--cookies-from-browser", "edge"]),
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    dernier = ""
    for i, (nom, fmt, extra) in enumerate(essais, 1):
        _check(cancel)
        tmp = uploads / ("url_" + secrets.token_hex(4))
        tmp.mkdir(parents=True, exist_ok=True)
        cmd = cmd0 + [
            "--no-playlist", "--no-progress", "--no-warnings", "--newline",
            "-f", fmt,
            "--merge-output-format", "mp4",
            "-o", str(tmp / "%(title).90B.%(ext)s"),
            "--print", "after_move:filepath",
        ] + extra + [url]
        if progress:
            if i == 1:
                progress("Téléchargement de la vidéo depuis l'URL…")
            else:
                progress(f"Téléchargement refusé ({dernier[:140]}) : "
                         f"nouvel essai {i}/{len(essais)} ({nom})…")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, creationflags=flags)
        t0 = time.time()
        try:
            while proc.poll() is None:
                _check(cancel)
                if time.time() - t0 > 1800.0:
                    proc.kill()
                    shutil.rmtree(tmp, ignore_errors=True)
                    raise RuntimeError("Téléchargement trop long (arrêté après 30 min).")
                time.sleep(0.25)
            out, err = proc.communicate()
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        if proc.returncode != 0:
            msg = re.sub(r"\x1b\[[0-9;]*m", "", (err or b"").decode("utf-8", "replace")).strip()
            tail = " | ".join(line.strip() for line in msg.splitlines()[-3:] if line.strip())
            dernier = tail[-300:] or "yt-dlp a échoué."
            shutil.rmtree(tmp, ignore_errors=True)
            texte = msg.lower()
            # Refus du site (403, bot, connexion, format...) : on tente la methode
            # suivante. Une erreur claire et non reessayable (URL invalide...) sort
            # tout de suite.
            reessayable = any(k in texte for k in (
                "403", "forbidden", "unable to download", "sign in", "bot",
                "429", "too many requests", "timed out", "connection",
                "temporar", "no video formats", "requested format is not available",
                "unable to extract", "failed to download", "http error 5"))
            if reessayable and i < len(essais):
                continue
            raise RuntimeError(f"Téléchargement impossible : {dernier}")
        lines = [ln.strip() for ln in (out or b"").decode("utf-8", "replace").splitlines() if ln.strip()]
        downloaded: Optional[Path] = None
        for ln in reversed(lines):
            cand = Path(ln)
            if cand.is_file():
                downloaded = cand
                break
        if downloaded is None:
            media = [p for p in tmp.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_EXTS]
            downloaded = media[0] if media else None
        if downloaded is None:
            shutil.rmtree(tmp, ignore_errors=True)
            dernier = "Téléchargement terminé mais aucun fichier média trouvé."
            if i < len(essais):
                continue
            raise RuntimeError(dernier)
        ext = downloaded.suffix.lower()
        if ext not in ALLOWED_EXTS:
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError(f"Format téléchargé non pris en charge ({ext or 'inconnu'}).")
        base = downloaded.stem.strip() or "video"
        final = uploads / f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}{ext}"
        os.replace(downloaded, final)
        shutil.rmtree(tmp, ignore_errors=True)
        if progress:
            size_mb = final.stat().st_size / 1048576.0
            progress(f"Vidéo téléchargée : « {base}{ext} » ({size_mb:.1f} Mo).")
        return final, base + ext
    raise RuntimeError(f"Téléchargement impossible : {dernier or 'yt-dlp a échoué.'}")


def resolve_upload(root: Path, token: str) -> Optional[Path]:
    t = str(token or "").strip()
    if not t or Path(t).name != t or "/" in t or "\\" in t or ".." in t:
        return None
    d = (Path(root) / "uploads").resolve()
    p = (d / t).resolve()
    try:
        p.relative_to(d)
    except ValueError:
        return None
    return p if p.is_file() else None


# ---------------------------------------------------- diarisation / locuteurs
def _cosine(a, b) -> float:
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    b = np.asarray(b, dtype=np.float32).reshape(-1)
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def diarize_segments(samples, segments, rate: int = INPUT_RATE, embed_fn=None,
                     threshold: float = DIARIZE_THRESHOLD,
                     max_speakers: int = MAX_SPEAKERS) -> list[dict]:
    """Associe un locuteur (S1, S2, ...) a chaque segment transcrit.

    Chaque phrase est representee par une empreinte vocale (WeSpeaker) ; on la
    compare aux centroides des locuteurs deja trouves (similarite cosinus). Si
    aucune ne depasse `threshold`, un nouveau locuteur est cree.
    """
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if embed_fn is None:
        from .voiceprint import _embed as embed_fn  # type: ignore
    clusters: list[dict] = []
    labels: list[str] = []
    last_label = ""
    min_len = int(rate * 0.35)
    for seg in segments:
        a = max(0, int(float(seg.get("start") or 0.0) * rate))
        b = min(x.size, int(float(seg.get("end") or 0.0) * rate))
        clip = x[a:b]
        if clip.size > rate * 10:
            clip = clip[: rate * 10]
        label = ""
        rms = float(np.sqrt(np.mean(clip.astype(np.float64) ** 2))) if clip.size else 0.0
        if clip.size >= min_len and rms > 0.002:
            try:
                v = np.asarray(embed_fn(clip), dtype=np.float32).reshape(-1)
            except Exception:
                v = None
            if v is not None and v.size:
                nv = float(np.linalg.norm(v))
                if nv > 0:
                    v = v / nv
                    best_i, best_s = -1, -1.0
                    for i, c in enumerate(clusters):
                        sim = _cosine(v, c["mean"])
                        if sim > best_s:
                            best_s, best_i = sim, i
                    if best_i >= 0 and (best_s >= threshold or len(clusters) >= max_speakers):
                        c = clusters[best_i]
                        c["sum"] = c["sum"] + v
                        c["count"] += 1
                        m = c["sum"]
                        nm = float(np.linalg.norm(m))
                        if nm > 0:
                            c["mean"] = m / nm
                        label = c["label"]
                    else:
                        lab = f"S{len(clusters) + 1}"
                        clusters.append({"sum": v.copy(), "count": 1,
                                         "mean": v.copy(), "label": lab})
                        label = lab
        if not label:
            label = last_label or (clusters[0]["label"] if clusters else "S1")
            if not clusters:
                clusters.append({"sum": np.zeros(1, dtype=np.float32), "count": 1,
                                 "mean": np.ones(1, dtype=np.float32), "label": "S1"})
        last_label = label
        labels.append(label)
    out = []
    for seg, lab in zip(segments, labels):
        item = dict(seg)
        item["speaker"] = lab
        out.append(item)
    return out


def build_speaker_references(samples, segments, rate: int = INPUT_RATE,
                             max_s: float = 12.0) -> dict:
    """Assemble un echantillon de reference propre pour chaque locuteur.

    Renvoie {locuteur: {samples, speech_s, segments, ref_text}} : les extraits
    parles du locuteur (sans silence ni autres voix) et le texte qu'il prononce
    (necessaire au clone complet ICL de Qwen3-TTS).
    """
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    groups: dict[str, list[dict]] = {}
    for seg in segments:
        spk = str(seg.get("speaker") or "S1")
        groups.setdefault(spk, []).append(seg)
    refs: dict[str, dict] = {}
    limit = int(rate * max(0.5, float(max_s)))
    for spk, segs in groups.items():
        segs = sorted(segs, key=lambda s: float(s.get("start") or 0.0))
        parts: list[np.ndarray] = []
        texts: list[str] = []
        total = 0
        for seg in segs:
            a = max(0, int((float(seg.get("start") or 0.0) - 0.03) * rate))
            b = min(x.size, int((float(seg.get("end") or 0.0) + 0.03) * rate))
            if b <= a:
                continue
            clip = x[a:b]
            if parts and total + clip.size > limit:
                break
            parts.append(clip)
            texts.append(str(seg.get("text") or "").strip())
            total += clip.size
            if total >= limit:
                break
        if not parts:
            continue
        audio = np.concatenate(parts).astype(np.float32)
        refs[spk] = {
            "samples": audio,
            "speech_s": round(audio.size / float(rate), 2),
            "segments": len(parts),
            "ref_text": " ".join(t for t in texts if t).strip(),
        }
    return refs


# ----------------------------------------------------- transcription / trad
_WHISPER_CACHE: dict = {}
_WHISPER_LOCK = threading.Lock()
_WHISPER_NAME_CACHE: dict = {}


def _hf_cached_model(name: str) -> bool:
    """True si un modele faster-whisper est deja telecharge dans le cache HF."""
    hub = Path.home() / ".cache" / "huggingface" / "hub"
    repo = f"models--Systran--faster-whisper-{name}"
    return (hub / repo).is_dir()


def pick_whisper_model(settings: dict) -> tuple[str, bool]:
    """(modele, local_files_only) : 'auto' privilegie large-v3 si deja en cache."""
    want = str(settings.get("dub_asr_model") or "auto").strip()
    if want and want.lower() != "auto":
        return want, _hf_cached_model(want)
    if _hf_cached_model("large-v3"):
        return "large-v3", True
    return str(settings.get("local_whisper_model") or "large-v3").strip() or "large-v3", False


_NVIDIA_DLL_HANDLES: list = []
_NVIDIA_DLLS_READY = False


def _enable_nvidia_dlls() -> None:
    """Ajoute les DLL CUDA installees par pip (nvidia-cublas-cu12, cudnn...) au chemin.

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
    roots: list[Path] = []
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


def load_dub_whisper(settings: dict, log: Callable[[str], None], force_cpu: bool = False):
    """Charge (ou reutilise) faster-whisper pour l'ecoute d'une video."""
    model_name, local_only = pick_whisper_model(settings)
    fallback = str(settings.get("local_whisper_model") or "large-v3").strip() or "large-v3"
    dev_pref = str(settings.get("local_device") or "auto").strip().lower()
    want_gpu = (not force_cpu) and dev_pref in ("auto", "cuda", "gpu")
    if want_gpu:
        _enable_nvidia_dlls()
    attempts: list[tuple[str, str, str, bool]] = []
    if want_gpu:
        # int8_float16 : ~1 Go de VRAM au lieu de ~3 Go pour large-v3 (8 Go de GPU
        # partages avec Qwen3-TTS et le traducteur) et decode ~2x plus vite.
        attempts.append((model_name, "cuda", "int8_float16", local_only))
    attempts.append((model_name, "cpu", "int8", local_only))
    if fallback and fallback != model_name:
        if want_gpu:
            attempts.append((fallback, "cuda", "int8_float16", False))
        attempts.append((fallback, "cpu", "int8", False))
    last_exc: Optional[Exception] = None
    for name, dev, ct, only_local in attempts:
        key = (name, dev, ct, only_local)
        with _WHISPER_LOCK:
            if key in _WHISPER_CACHE:
                return _WHISPER_CACHE[key]
        try:
            from faster_whisper import WhisperModel
            log(f"Chargement de Whisper '{name}' ({dev}, {ct}) pour écouter la vidéo…")
            t0 = time.time()
            model = WhisperModel(name, device=dev, compute_type=ct,
                                 local_files_only=only_local)
            try:
                model._dub_device = dev
            except Exception:
                pass
            with _WHISPER_LOCK:
                _WHISPER_CACHE[key] = model
            log(f"Whisper prêt ({name}, {dev}, {time.time() - t0:.0f} s).")
            return model
        except Exception as exc:
            last_exc = exc
            log(f"Whisper '{name}' sur {dev} indisponible : {str(exc)[:160]}")
    raise RuntimeError(f"Reconnaissance vocale indisponible : {last_exc}")


def _drop_whisper_model(model) -> None:
    """Retire un modele du cache (ex. CUDA inutilisable -> on recharge en CPU)."""
    with _WHISPER_LOCK:
        for key in [k for k, v in _WHISPER_CACHE.items() if v is model]:
            _WHISPER_CACHE.pop(key, None)


_HALLUCINATION_RE = re.compile(
    r"((?:ご視聴|ご覧)(?:\s*いただき)?[、,]?\s*ありがとうございま(?:した|す)|最後まで\s*ご視聴|"
    r"見てくれてありがとう|チャンネル登録|高評価|お疲れ様でした|おつかれさまです|次回もお楽しみに|"
    r"次回予告|エンディング|thanks?\s*for\s*watching|subscribe\s+to|"
    r"sous-titres?\s+(?:r[ée]alis|par)|amara\.org|subtitles?\s+by|\bBGM\b)",
    re.IGNORECASE,
)


def _clips_duration(flat: list[float]) -> float:
    return sum(flat[i + 1] - flat[i] for i in range(0, len(flat) - 1, 2))


def vad_clip_timestamps(samples, rate: int = INPUT_RATE, threshold: float = 0.35,
                        min_silence_ms: int = 350, pad_ms: int = 150) -> list[float]:
    """Decoupe l'audio en extraits de parole (jusqu'a 8 s) pour Whisper.

    Le VAD Silero est fourni avec faster-whisper (aucun telechargement). Passer
    ces extraits en `clip_timestamps` evite que Whisper derive sur 40-90 s de
    musique/combats : chaque replique garde un timestamp court et precis, ce qui
    est indispensable pour caler la VF sur la video.
    """
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
    except Exception:
        return []
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return []
    try:
        opts = VadOptions(threshold=float(threshold), min_silence_duration_ms=int(min_silence_ms),
                          speech_pad_ms=int(pad_ms), max_speech_duration_s=8.0)
        chunks = get_speech_timestamps(x, opts, sampling_rate=int(rate))
    except Exception:
        return []
    flat: list[float] = []
    for c in chunks:
        a = float(c.get("start", 0)) / float(rate)
        b = float(c.get("end", 0)) / float(rate)
        if b - a >= 0.15:
            flat.extend([round(a, 3), round(b, 3)])
    return flat


def cleanup_whisper_segments(segments: list[dict]) -> list[dict]:
    """Trie les repliques et supprime les doublons contenus dans un autre segment."""
    segs = sorted(segments, key=lambda s: (float(s.get("start") or 0.0),
                                           -float(s.get("end") or 0.0)))
    out: list[dict] = []
    for seg in segs:
        if not out:
            out.append(seg)
            continue
        prev = out[-1]
        if float(seg["start"]) < float(prev["end"]) - 0.05 and float(seg["end"]) <= float(prev["end"]) + 0.2:
            # seg est contenu dans prev : on garde la replique la plus fiable
            q_prev = len(prev.get("text") or "") * (1.0 - min(1.0, float(prev.get("_nsp") or 0.0)))
            q_seg = len(seg.get("text") or "") * (1.0 - min(1.0, float(seg.get("_nsp") or 0.0)))
            if q_seg > q_prev * 1.25:
                out[-1] = seg
            continue
        out.append(seg)
    for seg in out:
        seg.pop("_nsp", None)
    return out


def _run_whisper_no_vad(model, x, source_lang: Optional[str], duration: float,
                        cancel, progress: Optional[Callable[[float], None]]
                        ) -> tuple[list[dict], str]:
    """Repli quand le VAD ne voit presque aucune voix (musique/effets tres forts).

    Whisper ecoute tout le mix sans VAD avec les timestamps par mot : chaque
    groupe de mots dense devient une replique (les derives sur la musique sont
    ecartees) et les hallucinations (sous-titres YouTube, BGM, repetitions) sont
    filtrees.
    """
    kwargs = dict(language=source_lang, beam_size=5, condition_on_previous_text=False,
                  word_timestamps=True)
    segments_iter, info = model.transcribe(x, vad_filter=False, **kwargs)
    lang = str(getattr(info, "language", "") or source_lang or "")
    out: list[dict] = []
    for seg in segments_iter:
        _check(cancel)
        no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        compression = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
        seg_start = max(0.0, float(getattr(seg, "start", 0.0) or 0.0))
        seg_end = min(max(seg_start, float(getattr(seg, "end", seg_start) or seg_start)), duration)
        if progress is not None:
            progress(min(1.0, seg_end / duration))
        raw_text = re.sub(r"\s+", " ", str(getattr(seg, "text", "") or "")).strip()
        if not raw_text or no_speech > 0.65 or compression > 2.0:
            continue
        if _HALLUCINATION_RE.search(raw_text):
            continue
        words = list(getattr(seg, "words", None) or [])
        clusters: list[list] = []
        cur: list = []
        for w in words:
            ws = float(getattr(w, "start", 0.0) or 0.0)
            prev_end = float(getattr(cur[-1], "end", 0.0) or 0.0) if cur else ws
            if cur and ws - prev_end > 0.9:
                clusters.append(cur)
                cur = []
            cur.append(w)
        if cur:
            clusters.append(cur)
        if not clusters:
            if seg_end - seg_start >= 0.45 and len(raw_text) >= 2:
                out.append({"start": round(seg_start, 3), "end": round(max(seg_start + 0.2, seg_end), 3),
                            "text": raw_text, "_nsp": no_speech})
            continue
        for cl in clusters:
            text = re.sub(r"\s+", " ", "".join(str(getattr(w, "word", "") or "") for w in cl)).strip()
            st = max(0.0, float(getattr(cl[0], "start", 0.0) or 0.0))
            en = min(duration, float(getattr(cl[-1], "end", st) or st))
            if en - st < 0.45 or len(text) < 2 or _HALLUCINATION_RE.search(text):
                continue
            out.append({"start": round(st, 3), "end": round(en, 3), "text": text,
                        "_nsp": no_speech})
    if progress is not None:
        progress(1.0)
    return cleanup_whisper_segments(out), lang


def _run_whisper(model, x, source_lang: Optional[str], duration: float,
                 cancel, progress: Optional[Callable[[float], None]],
                 sparse: bool = False) -> tuple[list[dict], str]:
    """Execute une transcription complete et materialise les segments tout de suite.

    Les extraits de parole du VAD Silero sont transcrits separement (clip_timestamps)
    pour des timestamps precis. Si le VAD ne voit presque aucune voix (musique
    forte), on passe en mode sans VAD avec timestamps par mot. En mode `sparse`
    (piste voix isolee par Demucs), le VAD descend bas et le filtrage est strict.
    Les hallucinations (sous-titres YouTube, passages sans parole) sont filtrees.
    """
    kwargs = dict(language=source_lang, beam_size=5, condition_on_previous_text=False,
                  word_timestamps=False)
    if sparse:
        clips = vad_clip_timestamps(x, threshold=0.06, min_silence_ms=300, pad_ms=200)
    else:
        clips = vad_clip_timestamps(x)
        if _clips_duration(clips) < max(2.5, 0.08 * duration):
            return _run_whisper_no_vad(model, x, source_lang, duration, cancel, progress)
    if not clips:
        return _run_whisper_no_vad(model, x, source_lang, duration, cancel, progress)
    kwargs["clip_timestamps"] = clips
    segments_iter, info = model.transcribe(x, **kwargs)
    lang = str(getattr(info, "language", "") or source_lang or "")
    out: list[dict] = []
    for seg in segments_iter:
        _check(cancel)
        no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        start = max(0.0, float(getattr(seg, "start", 0.0) or 0.0))
        end = max(start + 0.2, float(getattr(seg, "end", 0.0) or (start + 0.2)))
        end = min(end, max(start + 0.2, duration))
        if progress is not None:
            progress(min(1.0, end / duration))
        text = re.sub(r"\s+", " ", str(getattr(seg, "text", "") or "")).strip()
        compression = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
        if sparse:
            if not text or len(text) < 2 or no_speech > 0.65:
                continue
            if compression > 2.0 or _HALLUCINATION_RE.search(text):
                continue
            if (end - start) < 0.35 or ((end - start) > 25.0 and no_speech > 0.30):
                continue
        else:
            if not text or no_speech > 0.80:
                continue
            if compression > 2.4 and len(text) > 20:
                continue  # boucle de repetition typique d'une hallucination
            if (end - start) > 20.0 and no_speech > 0.35:
                continue  # segment etire sur de la musique
            if _HALLUCINATION_RE.search(text) and (no_speech > 0.30 or (end - start) > 15.0):
                continue
        out.append({"start": round(start, 3), "end": round(end, 3), "text": text,
                    "_nsp": no_speech})
    if progress is not None:
        progress(1.0)
    return cleanup_whisper_segments(out), lang


def _batched_pipe(model):
    """BatchedInferencePipeline attache au modele (cree une seule fois)."""
    pipe = getattr(model, "_dub_batched_pipe", None)
    if pipe is None:
        from faster_whisper import BatchedInferencePipeline
        pipe = BatchedInferencePipeline(model)
        try:
            model._dub_batched_pipe = pipe
        except Exception:
            pass
    return pipe


def _run_whisper_batched(model, x, source_lang: Optional[str], duration: float,
                         cancel, progress: Optional[Callable[[float], None]],
                         sparse: bool = False) -> tuple[list[dict], str]:
    """Transcription GPU par lots : plusieurs extraits decodes en meme temps.

    Le VAD Silero decoupe la parole en extraits (8 s max) puis Whisper les decode
    par paquets de WHISPER_BATCH_SIZE avec les timestamps par segment
    (without_timestamps=False). Mesure sur large-v3 CUDA : ~2 a 2,5 fois plus
    rapide que le decodage extrait par extrait, a sortie identique.
    """
    from faster_whisper.vad import VadOptions
    pipe = _batched_pipe(model)

    def _pass(threshold: float, strict: bool):
        vad = VadOptions(threshold=threshold,
                         min_silence_duration_ms=300 if strict else 350,
                         speech_pad_ms=200 if strict else 150,
                         max_speech_duration_s=8.0)
        segments_iter, info = pipe.transcribe(
            x, language=source_lang, beam_size=1, best_of=1,
            batch_size=WHISPER_BATCH_SIZE, condition_on_previous_text=False,
            without_timestamps=False, vad_filter=True, vad_parameters=vad)
        lang = str(getattr(info, "language", "") or source_lang or "")
        voiced = float(getattr(info, "duration_after_vad", 0.0) or 0.0)
        out: list[dict] = []
        for seg in segments_iter:
            _check(cancel)
            no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            compression = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
            start = max(0.0, float(getattr(seg, "start", 0.0) or 0.0))
            end = max(start + 0.2, float(getattr(seg, "end", 0.0) or (start + 0.2)))
            end = min(end, max(start + 0.2, duration))
            if progress is not None:
                progress(min(1.0, end / duration))
            text = re.sub(r"\s+", " ", str(getattr(seg, "text", "") or "")).strip()
            if strict:
                if not text or len(text) < 2 or no_speech > 0.65:
                    continue
                if compression > 2.0 or _HALLUCINATION_RE.search(text):
                    continue
                if (end - start) < 0.35 or ((end - start) > 25.0 and no_speech > 0.30):
                    continue
            else:
                if not text or no_speech > 0.80:
                    continue
                if compression > 2.4 and len(text) > 20:
                    continue
                if (end - start) > 20.0 and no_speech > 0.35:
                    continue
                if _HALLUCINATION_RE.search(text) and (no_speech > 0.30 or (end - start) > 15.0):
                    continue
            out.append({"start": round(start, 3), "end": round(end, 3), "text": text,
                        "_nsp": no_speech})
        return out, lang, voiced

    out, lang, voiced = _pass(0.06 if sparse else 0.35, bool(sparse))
    if not sparse and voiced < max(2.5, 0.08 * duration):
        # Peu de voix detectee (musique forte) sans separation : deuxieme passe
        # avec un seuil VAD bas et un filtrage strict.
        out, lang, _voiced = _pass(0.06, True)
    if progress is not None:
        progress(1.0)
    return cleanup_whisper_segments(out), lang


def _run_whisper_auto(model, x, source_lang: Optional[str], duration: float,
                      cancel, progress: Optional[Callable[[float], None]],
                      sparse: bool = False, log: Optional[Callable[[str], None]] = None
                      ) -> tuple[list[dict], str]:
    """Sur GPU : transcription par lots ; sinon (ou en cas d'echec) : mode classique.

    Le mode `sparse` (piste voix isolee par Demucs, musique tres forte) reste en
    mode classique : le decodage par lots force beam_size=1 et etire les repliques
    sur 40 s et plus quand la piste est incertaine ; le faisceau 5 donne des
    segments courts et stables (mesure sur une video de combat musique+voix).
    """
    if getattr(model, "_dub_device", "") == "cuda" and not sparse:
        try:
            return _run_whisper_batched(model, x, source_lang, duration, cancel,
                                        progress, sparse=sparse)
        except DubCancelled:
            raise
        except Exception as exc:
            if log:
                log(f"Transcription par lots indisponible ({str(exc)[:120]}) : mode classique.")
    return _run_whisper(model, x, source_lang, duration, cancel, progress, sparse=sparse)


def transcribe_audio(samples, settings: dict, log: Callable[[str], None],
                     cancel=None, progress: Optional[Callable[[float], None]] = None,
                     sparse: bool = False) -> tuple[list[dict], str]:
    """Transcrit tout l'audio avec timestamps (Whisper)."""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if x.size < int(INPUT_RATE * 0.25):
        return [], ""
    duration = max(0.5, x.size / float(INPUT_RATE))
    model = load_dub_whisper(settings, log)
    source_lang = str(settings.get("source_language") or "").strip() or None
    try:
        return _run_whisper_auto(model, x, source_lang, duration, cancel,
                                 progress, sparse=sparse, log=log)
    except DubCancelled:
        raise
    except Exception as exc:
        msg = str(exc)
        if getattr(model, "_dub_device", "") == "cuda":
            log(f"Whisper sur GPU indisponible ({msg[:140]}) : bascule sur le processeur…")
            _drop_whisper_model(model)
            cpu = load_dub_whisper(settings, log, force_cpu=True)
            try:
                return _run_whisper_auto(cpu, x, source_lang, duration, cancel,
                                         progress, sparse=sparse, log=log)
            except DubCancelled:
                raise
            except Exception as exc2:
                raise RuntimeError(f"Transcription impossible (Whisper CPU) : {exc2}")
        raise RuntimeError(f"Transcription impossible : {msg}")


def translate_segments(segments: list[dict], source_lang: str, target: str,
                       backend: str, log: Callable[[str], None], cancel=None,
                       progress: Optional[Callable[[float], None]] = None) -> None:
    """Traduit chaque replique (ajoute `fr`) avec le moteur configure."""
    from .translate import translate_text

    src = normalize_lang(source_lang)
    tgt = normalize_lang(target) or "fr"
    cache: dict[str, str] = {}
    total = max(1, len(segments))
    fails = 0
    for i, seg in enumerate(segments):
        _check(cancel)
        text = str(seg.get("text") or "").strip()
        fr = ""
        if text:
            if src == tgt:
                fr = text
            elif text in cache:
                fr = cache[text]
            else:
                last_exc: Optional[Exception] = None
                for b in (backend or "auto",):
                    try:
                        fr = str(translate_text(text, source=src, target=tgt,
                                                backend=b) or "").strip()
                        if fr:
                            break
                    except Exception as exc:
                        last_exc = exc
                if not fr:
                    fails += 1
                    if fails <= 5:
                        log(f"Traduction impossible pour « {text[:60]}… » ({last_exc}).")
                else:
                    cache[text] = fr
        seg["fr"] = fr or text
        if progress is not None:
            progress((i + 1) / total)


# -------------------------------------------------------- synthese / mixage
def format_vtt_ts(t: float) -> str:
    ms = int(round(max(0.0, float(t)) * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def format_vtt(segments: list[dict], key: str = "fr") -> str:
    """Genere un fichier WebVTT a partir des segments (start, end, fr/src)."""
    lines = ["WEBVTT", ""]
    for seg in segments:
        text = str(seg.get(key) if seg.get(key) is not None else seg.get("text") or "").strip()
        if not text:
            continue
        text = text.replace("-->", "->").replace("\r", "")
        text = re.sub(r"\n{2,}", "\n", text)
        start = max(0.0, float(seg.get("start") or 0.0))
        end = max(start + 0.3, float(seg.get("end") or start + 2.0))
        lines.append(f"{format_vtt_ts(start)} --> {format_vtt_ts(end)}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def select_engine(settings: dict, requested: str = "auto") -> str:
    """Moteur de doublage : Qwen / Alibaba LiveTranslate si une cle DashScope existe, sinon local."""
    req = str(requested or settings.get("dub_engine") or "auto").strip().lower()
    has_key = bool(str(settings.get("api_key") or "").strip())
    if req in ("local", "qwen3tts", "local_tts"):
        return "local"
    if req in ("qwen_live", "qwen", "live", "cloud"):
        return "qwen_live" if has_key else "local"
    return "qwen_live" if has_key else "local"


def fit_pcm_to_slot(pcm: bytes, rate: int, slot_s: float) -> bytes:
    """Accelere legerement une synthese (atempo, hauteur gardee) pour tenir dans le creneau."""
    if not pcm or slot_s <= 0.0:
        return pcm
    dur = len(pcm) / 2.0 / float(rate)
    if dur <= slot_s * 1.03 or slot_s < 0.3:
        return pcm
    tempo = min(MAX_SEGMENT_FIT_TEMPO, max(1.02, dur / max(0.05, slot_s)))
    if tempo <= 1.02:
        return pcm
    from .local import _speed_pcm16
    return _speed_pcm16(pcm, rate=rate, tempo=tempo)


def parse_range(header: str, size: int) -> Optional[tuple[int, int]]:
    """Plage HTTP `Range: bytes=...` -> (debut, fin) inclusifs ; None si absente/invalide.

    Gere `bytes=a-b`, `bytes=a-` et `bytes=-n` (n derniers octets). Une seule
    plage est prise en compte (les navigateurs video n'en demandent qu'une).
    """
    if not header or size <= 0:
        return None
    h = str(header).strip()
    if not h.lower().startswith("bytes="):
        return None
    spec = h[6:].split(",")[0].strip()
    if "-" not in spec:
        return None
    a, _, b = spec.partition("-")
    a, b = a.strip(), b.strip()
    try:
        if a == "":
            if not b:
                return None
            n = int(b)
            if n <= 0:
                return None
            start = max(0, size - n)
            end = size - 1
        else:
            start = int(a)
            if start < 0 or start >= size:
                return None
            end = int(b) if b else size - 1
            if end < start:
                return None
            end = min(end, size - 1)
    except (TypeError, ValueError):
        return None
    return start, end


def demucs_available() -> bool:
    """True si Demucs est installe (separation voix / musique)."""
    import importlib.util
    try:
        return importlib.util.find_spec("demucs") is not None
    except Exception:
        return False


def separate_vocals(samples, job_dir: Path, duration: float, cancel=None,
                     log: Optional[Callable[[str], None]] = None) -> Optional[dict]:
    """Separe voix et accompagnement (Demucs htdemucs, 2 tiges) quand la musique
    couvre les voix. Renvoie {"vocals": 16 kHz mono, "bed": 24 kHz mono} ou None."""
    try:
        import soundfile as sf
        from scipy.signal import resample_poly
    except Exception:
        return None
    wav_in = Path(job_dir) / "source_16k.wav"
    if not wav_in.exists():
        return None
    out_root = Path(job_dir) / "demucs"
    shutil.rmtree(out_root, ignore_errors=True)
    cmd = [sys.executable, "-m", "demucs", "--two-stems", "vocals", "-n", "htdemucs",
           "--out", str(out_root), str(wav_in)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    t0 = time.time()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=env, creationflags=flags)
    except Exception as exc:
        if log:
            log(f"Séparation voix/musique impossible : {str(exc)[:120]}")
        return None
    try:
        while proc.poll() is None:
            _check(cancel)
            if time.time() - t0 > max(240.0, float(duration) * 5.0):
                proc.kill()
                if log:
                    log("Séparation voix/musique abandonnée (trop lente).")
                return None
            time.sleep(0.3)
        if proc.returncode != 0:
            if log:
                log("Séparation voix/musique indisponible (Demucs a échoué).")
            return None
        stem = out_root / "htdemucs" / wav_in.stem
        voc_path = stem / "vocals.wav"
        bed_path = stem / "no_vocals.wav"
        if not voc_path.exists() or not bed_path.exists():
            return None
        y, sr = sf.read(str(voc_path), dtype="float32", always_2d=True)
        voc = np.asarray(y.mean(axis=1), dtype=np.float32)
        if sr != INPUT_RATE:
            voc = resample_poly(voc, INPUT_RATE, int(sr)).astype(np.float32)
        y2, sr2 = sf.read(str(bed_path), dtype="float32", always_2d=True)
        bed = np.asarray(y2.mean(axis=1), dtype=np.float32)
        if sr2 != OUTPUT_RATE:
            bed = resample_poly(bed, OUTPUT_RATE, int(sr2)).astype(np.float32)
        return {"vocals": voc, "bed": bed}
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        shutil.rmtree(out_root, ignore_errors=True)


def resample_to_rate(samples, src_rate: int, dst_rate: int) -> np.ndarray:
    """Reechantillonne un signal par blocs de 2 min (memoire limitee, films longs)."""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if x.size == 0 or int(src_rate) == int(dst_rate):
        return x.astype(np.float32, copy=False)
    src_rate, dst_rate = int(src_rate), int(dst_rate)
    out_len = max(1, int(round(x.size * float(dst_rate) / float(src_rate))))
    out = np.empty(out_len, dtype=np.float32)
    ratio = float(dst_rate) / float(src_rate)
    resample_poly = None
    up = down = 0
    try:
        from math import gcd
        from scipy.signal import resample_poly as _rp
        g = gcd(src_rate, dst_rate)
        up, down = dst_rate // g, src_rate // g
        resample_poly = _rp
    except Exception:
        resample_poly = None
    chunk = int(dst_rate * 120)       # 2 minutes de sortie
    pad_s = 1024
    done = 0
    while done < out_len:
        end = min(out_len, done + chunk)
        if resample_poly is not None:
            i0 = int(done / ratio)
            i1 = min(x.size, int(end / ratio) + 1)
            a = max(0, i0 - pad_s)
            b = min(x.size, i1 + pad_s)
            y = resample_poly(x[a:b], up, down).astype(np.float32, copy=False)
            out_a = int(round(a * ratio))
            lo = max(done, out_a)
            hi = min(end, out_a + y.size)
            if hi > lo:
                out[lo:hi] = y[lo - out_a: hi - out_a]
        else:
            a_src = done / ratio
            b_src = end / ratio
            i0 = max(0, int(np.floor(a_src)))
            i1 = min(x.size, int(np.ceil(b_src)) + 1)
            xs = np.arange(i0, i1, dtype=np.float64)
            qs = np.arange(done, end, dtype=np.float64) / ratio
            out[done:end] = np.interp(qs, xs, x[i0:i1].astype(np.float64)).astype(np.float32)
        done = end
    return out


def speech_spans(track: np.ndarray, rate: int = OUTPUT_RATE, hop_s: float = 0.02,
                 thresh: float = 1e-4) -> list[dict]:
    """Plages (start, end en secondes) ou la piste VF contient vraiment de la voix.

    La piste issue de `mix_dub_audio` est a zero entre les repliques : les creux
    entre deux repliques (ou la fin longue d'un segment Whisper) ne sont pas des
    plages de parole et ne doivent pas baisser l'ambiance.
    """
    x = np.asarray(track, dtype=np.float32)
    if x.size == 0:
        return []
    hop = max(1, int(rate * hop_s))
    n = (x.size + hop - 1) // hop
    pad = np.zeros(n * hop, dtype=np.float32)
    pad[: x.size] = np.abs(x)
    on = pad.reshape(n, hop).max(axis=1) > thresh
    spans: list[dict] = []
    idx = np.flatnonzero(np.diff(np.concatenate(([0], on.astype(np.int8), [0]))))
    for k in range(0, idx.size - 1, 2):
        i, j = int(idx[k]), int(idx[k + 1])
        spans.append({"start": i * hop / float(rate),
                      "end": min(x.size, j * hop) / float(rate)})
    return spans


def mix_with_bed(track: np.ndarray, bed: np.ndarray, segments,
                 rate: int = OUTPUT_RATE, base_gain: float = 0.40,
                 duck_gain: float = 0.22) -> np.ndarray:
    """Ajoute la musique/les effets d'origine sous la VF, avec baisse pendant les repliques.

    Mixage en place de `track`, par blocs de 15 s : aucun gros tableau temporaire
    (indispensable pour les films d'1 h 30 et plus).
    """
    t = np.asarray(track)
    if t.dtype != np.float32:
        t = t.astype(np.float32)
    n = int(t.size)
    if bed is None or len(bed) == 0 or n == 0:
        return t
    m = min(n, len(bed))
    spans = []
    for seg in segments or []:
        a = max(0, int((float(seg.get("start") or 0.0) - 0.12) * rate))
        e = min(m, int((float(seg.get("end") or 0.0) + 0.12) * rate))
        if e > a:
            spans.append((a, e))
    spans.sort()
    w = max(1, int(rate * 0.12))
    k = (np.hanning(w + 2)[1:-1].astype(np.float64) if w > 1 else np.ones(1))
    k /= float(k.sum())
    margin = w + max(1, int(rate * 0.02))
    block = int(rate * 15.0)
    for c0 in range(0, m, block):
        c1 = min(m, c0 + block)
        s0 = max(0, c0 - margin)
        s1 = min(m, c1 + margin)
        g = np.full(s1 - s0, float(base_gain), dtype=np.float32)
        for a, e in spans:
            if e <= s0:
                continue
            if a >= s1:
                break
            lo = max(a, s0) - s0
            hi = min(e, s1) - s0
            if hi > lo:
                g[lo:hi] = float(duck_gain)
        gp = np.pad(g, (w // 2, w - 1 - w // 2), mode="edge")
        gs = np.convolve(gp, k, mode="valid").astype(np.float32)
        off = c0 - s0
        t[c0:c1] += np.asarray(bed[c0:c1], dtype=np.float32) * gs[off: off + (c1 - c0)]
    return t


def mix_dub_audio(duration_s: float, items, rate: int = OUTPUT_RATE) -> np.ndarray:
    """Place chaque replique (start_s, pcm16) sur la timeline et mixe en float32."""
    n = max(1, int(round(max(0.1, float(duration_s)) * rate)))
    track = np.zeros(n, dtype=np.float32)
    for start, pcm in items:
        if not pcm:
            continue
        x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if x.size == 0:
            continue
        # meme niveau pour toutes les repliques (Qwen peut sortir des lignes tres faibles)
        pk = float(np.max(np.abs(x)))
        if pk > 1e-4:
            x = x * (0.85 / pk)
        fade = min(int(rate * 0.008), x.size // 2)
        if fade > 0:
            x = x.copy()
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            x[:fade] *= ramp
            x[-fade:] *= ramp[::-1]
        off = int(round(max(0.0, float(start)) * rate))
        if off >= n:
            continue
        end = min(n, off + x.size)
        track[off:end] += x[: end - off]
    peak = float(np.max(np.abs(track))) if track.size else 0.0
    if peak > 0.98:
        track *= (0.98 / peak)
    return track.astype(np.float32)


def synth_qwen_local(url: str, voice: str, text: str, lang: str = "fr",
                     timeout: float = 180.0, clone_mode: str = "auto") -> bytes:
    """Synthese d'une replique avec la voix clonee du locuteur (serveur Qwen3-TTS local).

    clone_mode "auto" = clone complet ICL (timbre + intonation de reference :
    voix la plus ressemblante) ; "speaker_only" = empreinte du locuteur seule
    (sans accent etranger).
    """
    from .local import DEFAULT_QWEN_URL, _qwen_post, tts_text

    base = (url or DEFAULT_QWEN_URL).rstrip("/")
    code = normalize_lang(lang) or "fr"
    clean = tts_text(text)
    expected_s = max(1.2, len(clean) * 0.09 + 0.8)
    max_tokens = int(expected_s * 12.5) + 16
    # "auto" = clone complet ICL quand la voix a un texte de reference (cas du
    # doublage : le texte prononce est connu), sinon repli x-vector automatique.
    # "speaker_only" = timbre seul (sans l'audio ni le texte de reference).
    # temperature/top_p/top_k/repetition_penalty = reglages recommandes Qwen3-TTS.
    payload = {
        "input": clean, "voice": voice, "response_format": "pcm",
        "language": code, "clone_mode": clone_mode or "auto",
        "temperature": 0.9, "top_p": 0.95, "top_k": 50,
        "repetition_penalty": 1.05, "max_new_tokens": max_tokens,
    }
    last_exc: Optional[Exception] = None
    for attempt in range(2):
        try:
            pcm = _qwen_post(base + "/v1/audio/speech", payload, raw=True, timeout=timeout)
            if pcm:
                return pcm
            last_exc = RuntimeError("audio vide renvoyé par Qwen3-TTS")
        except Exception as exc:
            last_exc = exc
            time.sleep(0.15)
    raise last_exc or RuntimeError("synthèse Qwen3-TTS impossible")


_SUB_LANG_ISO = {
    "fr": "fra", "en": "eng", "es": "spa", "de": "deu", "it": "ita",
    "pt": "por", "nl": "nld", "ja": "jpn", "ko": "kor", "zh": "zho",
    "ar": "ara", "ru": "rus",
}


def mux_video(src, dub_wav, job_dir, log: Optional[Callable[[str], None]] = None) -> Optional[Path]:
    """Remux la video d'origine avec la piste VF et les sous-titres VF/original.

    Les sous-titres (dubbed_fr.vtt et source.vtt deja ecrits dans job_dir) sont
    integres dans le fichier MP4 (piste mov_text) en plus du lecteur web.
    """
    say = log or (lambda m: None)
    src = Path(src)
    job_dir = Path(job_dir)
    ff = _ffmpeg_exe()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    target = "fr"
    try:
        jp = job_dir / "job.json"
        if jp.exists():
            target = str(json.loads(jp.read_text(encoding="utf-8")).get("target_language") or "fr")
    except Exception:
        pass
    iso = _SUB_LANG_ISO.get(target.strip().lower()[:2], "und")
    subs: list[tuple[Path, str, str, bool]] = []     # (fichier, langue ISO, titre, defaut)
    for vtt, code, title, is_default in (
            (job_dir / "dubbed_fr.vtt", iso, "VF", True),
            (job_dir / "source.vtt", "und", "Original", False)):
        try:
            txt = vtt.read_text(encoding="utf-8")
        except Exception:
            continue
        if "-->" in txt:
            subs.append((vtt, code, title, is_default))
    candidates: list[tuple[Path, list[str], bool]] = []
    if src.suffix.lower() == ".webm":
        candidates.append((job_dir / "dubbed.webm",
                           ["-map", "0:v:0", "-map", "1:a:0",
                            "-c:v", "copy", "-c:a", "libopus", "-b:a", "128k"], False))
    candidates.append((job_dir / "dubbed.mp4",
                       ["-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"], True))
    candidates.append((job_dir / "dubbed.mp4",
                       ["-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"], True))
    last_err = ""
    for i, (out, opts, faststart) in enumerate(candidates):
        try:
            out.unlink()
        except OSError:
            pass
        sub_codec = "webvtt" if out.suffix.lower() == ".webm" else "mov_text"
        sub_opts: list[str] = []
        for j in range(len(subs)):
            sub_opts += ["-map", f"{2 + j}:0"]
        if subs:
            sub_opts += ["-c:s", sub_codec]
            for j, (_vtt, code, title, is_default) in enumerate(subs):
                sub_opts += [f"-metadata:s:s:{j}", f"language={code}",
                             f"-metadata:s:s:{j}", f"title={title}"]
                if is_default:
                    sub_opts += [f"-disposition:s:{j}", "default"]
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error",
               "-i", str(src), "-i", str(dub_wav)]
        for vtt, *_ in subs:
            cmd += ["-i", str(vtt)]
        cmd += opts + sub_opts
        if faststart:
            cmd += ["-movflags", "+faststart"]
        cmd.append(str(out))
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=7200, creationflags=flags)
        except Exception as exc:
            last_err = str(exc)
            continue
        if res.returncode == 0 and out.exists() and out.stat().st_size > 1000:
            if i >= 1:
                say("Vidéo ré-encodée en H.264/AAC pour la lecture dans le navigateur.")
            return out
        last_err = res.stderr.decode("utf-8", "replace").strip()[-300:]
    say(f"Montage vidéo impossible ({last_err or 'ffmpeg'}) : la VF sera jouée "
        "sur la vidéo d'origine.")
    return None


# ------------------------------------------------------- services locaux
def ensure_translate_ready(settings: dict, log: Callable[[str], None], cancel=None) -> None:
    backend = str(settings.get("translate_backend") or "auto").lower()
    if backend not in ("auto", "index_translate"):
        return
    try:
        from .local_mt import INDEX_URL, ensure_index_server, index_health
        if index_health(INDEX_URL):
            return
        log("Démarrage de la traduction locale Index-Translate 2B…")
        ensure_index_server(log=log)
        deadline = time.time() + 90
        while time.time() < deadline:
            _check(cancel)
            if index_health(INDEX_URL):
                return
            time.sleep(1.5)
        log("Index-Translate toujours en chargement : la traduction utilisera le repli disponible.")
    except DubCancelled:
        raise
    except Exception as exc:
        log(f"Traduction locale Index-Translate indisponible : {exc}")


def ensure_qwen_ready(settings: dict, log: Callable[[str], None],
                      cancel=None) -> str:
    from .local import DEFAULT_QWEN_URL, qwen_health
    url = str(settings.get("local_qwen_url") or DEFAULT_QWEN_URL).strip() or DEFAULT_QWEN_URL
    if qwen_health(url):
        return url
    log("Démarrage du serveur Qwen3-TTS local (clone multi-voix)…")
    try:
        from .server import ensure_qwen_server
        ensure_qwen_server(url, device=str(settings.get("local_device") or "auto"), log=log,
                           model=str(settings.get("local_qwen_model") or "auto"))
    except Exception as exc:
        log(f"Démarrage Qwen3-TTS impossible : {exc}")
    deadline = time.time() + 150
    while time.time() < deadline:
        _check(cancel)
        if qwen_health(url):
            return url
        time.sleep(2.0)
    raise RuntimeError(
        f"Serveur Qwen3-TTS local injoignable sur {url}. Lance-le : "
        "realtimetts-qwen-server --device gpu --clone-mode auto --port 18084"
    )


# ------------------------------------------------ synthese locale multi-voix
def ensure_selected_voice(url: str, settings: dict, voice: str) -> str:
    """Verifie qu'une voix clonee choisie existe cote Qwen3-TTS (sinon la reenregistre)."""
    from .local import qwen_list_voices, qwen_register_voice

    known = [str(v.get("name")) for v in qwen_list_voices(url) if v.get("name")]
    if voice in known:
        return voice
    for e in (settings.get("voice_memory") or {}).values():
        if not isinstance(e, dict) or str(e.get("voice") or "") != voice:
            continue
        ref = str(e.get("reference_wav") or "")
        if ref and os.path.exists(ref):
            qwen_register_voice(url, voice, ref, ref_text=str(e.get("ref_text") or ""))
            return voice
    raise RuntimeError(
        f"Voix clonée « {voice} » introuvable sur le serveur Qwen3-TTS et sans "
        "échantillon en mémoire : choisis « Auto (cloner chaque voix) » ou "
        "enregistre d'abord cette voix dans les Réglages."
    )


def run_local_tts(job: dict, refs: dict, job_dir: Path, settings: dict, url: str,
                  cancel, log: Callable[[str], None],
                  progress: Callable[[float], None], publish: Callable[[], None],
                  single_voice: str = ""):
    """Clone chaque voix aupres de Qwen3-TTS puis synthetise la VF complete.

    Si `single_voice` est fourni, toutes les repliques sont dites avec cette voix
    clonee (choisie par l'utilisateur) au lieu de cloner chaque locuteur.
    """
    from .local import qwen_clone_mode, qwen_delete_voice, qwen_register_voice

    target = job["target_language"]
    src_lang = normalize_lang(str(job.get("source_language") or ""))
    tgt_lang = normalize_lang(str(target or "")) or "fr"
    cross_lingual = (src_lang != tgt_lang) if src_lang else True
    clone_mode = qwen_clone_mode(str(settings.get("local_qwen_similarity") or "auto"),
                                 live=False, cross_lingual=cross_lingual)
    log("Clonage vocal : " + ("timbre seul (sans accent étranger, la voix d'origine est dans une autre langue)."
                              if clone_mode == "speaker_only" else
                              "clone complet (timbre + intonation de la voix d'origine)."))
    speakers = job["speakers"]
    voices: dict[str, str] = {}
    registered: list[str] = []
    single_voice = str(single_voice or "").strip()
    if single_voice:
        ensure_selected_voice(url, settings, single_voice)
        with _MANAGER_LIKE_LOCK_GUARD():
            job["voice_mode"] = "single"
            job["selected_voice"] = single_voice
            for spk in speakers:
                spk["voice"] = single_voice
                spk["cloned"] = False
                spk["note"] = "voix unique sélectionnée"
        log(f"Voix unique sélectionnée pour tout le doublage : '{single_voice}' "
            "(clonage multi-voix désactivé).")
        publish()
    try:
        if not single_voice:
            for i, spk in enumerate(speakers):
                _check(cancel)
                sid = str(spk["id"])
                ref = refs.get(sid)
                voice_name = re.sub(r"[^a-z0-9_]", "_",
                                    f"dub_{job['id'][-8:]}_{i + 1}".lower()).strip("_")
                if not ref or ref.get("samples") is None or ref["samples"].size < int(INPUT_RATE * 1.0):
                    with _MANAGER_LIKE_LOCK_GUARD():
                        spk["cloned"] = False
                        spk["note"] = "trop peu de parole"
                    publish()
                    continue
                ref_path = Path(job_dir) / f"voix_{sid.lower()}.wav"
                write_wav16(ref_path, normalize_peak(ref["samples"], 0.8), INPUT_RATE)
                try:
                    qwen_register_voice(url, voice_name, str(ref_path),
                                        ref_text=str(ref.get("ref_text") or ""))
                    voices[sid] = voice_name
                    registered.append(voice_name)
                    with _MANAGER_LIKE_LOCK_GUARD():
                        spk["voice"] = voice_name
                        spk["cloned"] = True
                        spk["speech_s"] = ref.get("speech_s", 0.0)
                        spk["segments"] = ref.get("segments", spk.get("segments", 0))
                    log(f"{spk.get('label', sid)} : voix clonée '{voice_name}' "
                        f"({ref.get('speech_s', 0.0):.1f} s de parole, {ref.get('segments', 0)} répliques).")
                except Exception as exc:
                    with _MANAGER_LIKE_LOCK_GUARD():
                        spk["cloned"] = False
                        spk["note"] = f"clone impossible : {str(exc)[:120]}"
                    log(f"{spk.get('label', sid)} : clonage impossible ({str(exc)[:160]}).")
                publish()
        fallback = single_voice or next(iter(voices.values()), "")
        if not fallback:
            raise RuntimeError("Aucune voix n'a pu être clonée par Qwen3-TTS (serveur local).")
        segs = job["segments"]
        total = max(1, len(segs))
        items: list[tuple[float, bytes]] = []
        fails = 0
        for idx, seg in enumerate(segs):
            _check(cancel)
            fr = str(seg.get("fr") or "").strip()
            if fr:
                voice = single_voice or voices.get(str(seg.get("speaker") or ""), fallback)
                start = float(seg.get("start") or 0.0)
                nxt = None
                for j in range(idx + 1, len(segs)):
                    st = float(segs[j].get("start") or 0.0)
                    if st > start + 0.05:
                        nxt = st
                        break
                end_limit = nxt if nxt is not None else float(job["duration"])
                slot = max(0.25, end_limit - start)
                try:
                    pcm = synth_qwen_local(url, voice, fr, target, clone_mode=clone_mode)
                    pcm = fit_pcm_to_slot(pcm, OUTPUT_RATE, slot)
                    # Voix naturelle (acceleration plafonnee) : si la replique
                    # precedente deborde encore, on decale legerement ce debut au
                    # lieu de superposer deux voix ; le calage se retablit au
                    # prochain silence.
                    if items:
                        prev_start, prev_pcm = items[-1]
                        prev_end = prev_start + (len(prev_pcm) / 2.0) / float(OUTPUT_RATE)
                        start = max(start, prev_end + 0.05)
                    items.append((start, pcm))
                except Exception as exc:
                    fails += 1
                    if fails <= 5:
                        log(f"Synthèse impossible pour « {fr[:50]}… » ({str(exc)[:160]}).")
            progress((idx + 1) / total)
        if not items:
            raise RuntimeError("Aucune réplique n'a pu être synthétisée en VF.")
        if fails:
            with _MANAGER_LIKE_LOCK_GUARD():
                job["warnings"].append(f"{fails} réplique(s) non synthétisée(s) par Qwen3-TTS.")
        return mix_dub_audio(float(job["duration"]), items, OUTPUT_RATE)
    finally:
        for v in registered:
            try:
                qwen_delete_voice(url, v)
            except Exception:
                pass


# ------------------------------------------------ doublage Qwen / Alibaba LiveTranslate (cle API)
def run_qwen_live_dub(samples, job: dict, settings: dict, cancel,
                      log: Callable[[str], None],
                      progress: Callable[[float], None]) -> np.ndarray:
    """Envoie l'audio complet a Qwen / Alibaba LiveTranslate (clonage multi-voix)."""
    from .qwen import QwenConfig, QwenSession

    parts: list[bytes] = []
    errors: list[str] = []
    cfg = QwenConfig(
        api_key=str(settings.get("api_key") or ""),
        workspace_id=str(settings.get("workspace_id") or "").strip(),
        region=str(settings.get("region") or "singapore"),
        model=str(settings.get("model") or "qwen3.8-livetranslate-flash-realtime"),
        target_language=str(job.get("target_language") or "fr"),
        source_language=str(job.get("source_language") or ""),
        audio_output=True,
        voice_clone=True,
        voice_clone_frequency="always",
        hotwords=dict(settings.get("hotwords") or {}),
        endpoint_override=str(settings.get("endpoint_override") or ""),
    )

    def on_audio(b: bytes) -> None:
        if b:
            parts.append(b)

    def on_error(msg: str) -> None:
        errors.append(str(msg))
        if len(errors) <= 5:
            log(f"Qwen / Alibaba LiveTranslate : {msg}")

    session = QwenSession(cfg, on_audio=on_audio, on_error=on_error,
                          on_status=lambda s: log(f"Qwen / Alibaba LiveTranslate : {s}"))
    session.start(timeout=25.0)
    try:
        pcm = dsp.to_int16_bytes(np.asarray(samples, dtype=np.float32).reshape(-1))
        chunk = int(INPUT_RATE * 0.25) * 2  # 0.25 s de PCM16
        pace = 0.25 / QWEN_DUB_RATE
        total = max(1, len(pcm))
        for off in range(0, len(pcm), chunk):
            _check(cancel)
            session.send_audio(pcm[off:off + chunk])
            progress(min(0.95, (off + chunk) / total))
            time.sleep(pace)
        wait = min(120.0, max(30.0, float(job.get("duration") or 30.0) * 0.6))
        session.finish(wait=wait)
    finally:
        try:
            session.close()
        except Exception:
            pass
    audio = b"".join(parts)
    if len(audio) < OUTPUT_RATE:  # moins de 0,5 s de voix traduite
        detail = errors[-1] if errors else "aucun audio renvoyé"
        raise RuntimeError(f"Qwen / Alibaba LiveTranslate n'a pas renvoyé de voix traduite ({detail}).")
    want = int(round(float(job["duration"]) * OUTPUT_RATE))
    x = np.frombuffer(audio[: want * 2] if len(audio) >= want * 2 else audio,
                      dtype="<i2").astype(np.float32) / 32768.0
    if x.size < want:
        x = np.concatenate([x, np.zeros(want - x.size, dtype=np.float32)])
    progress(1.0)
    return x[:want].astype(np.float32)


# ------------------------------------------------------------- gestion job
# Le runner local utilise un verrou partage injecte par DubManager ; hors
# manager (tests), ce garde-fou neutre evite un etat global.
class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_LOCAL_RUN_LOCK = _NoLock()


class _MANAGER_LIKE_LOCK_GUARD:
    """Verrou du manager courant pendant les mises a jour de locuteurs."""

    def __enter__(self):
        return _LOCAL_RUN_LOCK.__enter__()

    def __exit__(self, *exc):
        return _LOCAL_RUN_LOCK.__exit__(*exc)


class DubManager:
    """Gere un doublage a la fois (upload, pipeline en threads, etat pour l'UI)."""

    def __init__(self, root: Optional[Path] = None):
        global _LOCAL_RUN_LOCK
        self.root = Path(root) if root else DUB_DIR
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "uploads").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._emit: Callable[[str, dict], None] = lambda kind, payload: None
        self._job: Optional[dict] = None
        self._cancel = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_emit = 0.0
        _LOCAL_RUN_LOCK = self._lock
        self._load_latest()

    # ------------------------------------------------------------- sortie UI
    def set_emitter(self, emit: Callable[[str, dict], None]) -> None:
        self._emit = emit or (lambda kind, payload: None)

    def _url(self, job: dict, kind: str) -> str:
        files = job.get("files") or {}
        p = job.get("source_path") if kind == "original" else files.get(kind)
        if not p or not os.path.exists(p):
            return ""
        try:
            v = int(os.path.getmtime(p))
        except OSError:
            v = 0
        return f"/api/dub/media?job={urllib.parse.quote(str(job.get('id') or ''))}&kind={kind}&v={v}"

    def public_job(self, job: Optional[dict]) -> Optional[dict]:
        if not job:
            return None
        snap = copy.deepcopy({k: v for k, v in job.items() if not k.startswith("_")})
        snap.pop("files", None)
        snap.pop("source_path", None)
        files = job.get("files") or {}
        jid = str(job.get("id") or "")
        snap["job_id"] = jid
        snap["media"] = {
            "original_url": self._url(job, "original"),
            "dubbed_url": self._url(job, "dubbed") or self._url(job, "audio"),
            "audio_url": self._url(job, "audio"),
            "vtt_fr_url": self._url(job, "vtt_fr"),
            "vtt_src_url": self._url(job, "vtt_src"),
            "lipsync_url": self._url(job, "dubbed_lipsync"),
            "dubbed_plain_url": self._url(job, "dubbed_plain") or self._url(job, "dubbed") or self._url(job, "audio"),
            "has_video": bool(job.get("has_video")),
            "dubbed_is_video": bool(files.get("dubbed") and os.path.exists(files.get("dubbed") or "")),
            "has_lipsync": bool(self._url(job, "dubbed_lipsync")),
            "download_name": job.get("name") or jid,
        }
        return snap

    def status(self) -> dict:
        with self._lock:
            job = self.public_job(self._job)
        if not job:
            return {"ok": True, "job": None, "busy": False}
        return {"ok": True, "job": job,
                "busy": job.get("state") in ("queued", "running", "cancelling")}

    def _emit_pub(self, kind: str, payload: dict) -> None:
        try:
            self._emit(kind, payload)
        except Exception:
            pass

    def _emit_log(self, msg: str) -> None:
        try:
            self._emit("log", {"msg": msg})
        except Exception:
            pass

    def _publish(self, job: dict, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_emit < 0.35:
                return
            self._last_emit = now
            snap = self.public_job(job)
        self._emit_pub("dub", {"job": snap})

    # ------------------------------------------------------- persistance job
    def _job_dir(self, job_id: str) -> Path:
        return self.root / str(job_id)

    def _save_job(self, job: dict) -> None:
        with self._lock:
            data = copy.deepcopy({k: v for k, v in job.items() if not k.startswith("_")})
        d = self._job_dir(job["id"])
        try:
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / "job.json.tmp"
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, d / "job.json")
            latest = self.root / "latest.json"
            tmp2 = self.root / "latest.json.tmp"
            tmp2.write_text(json.dumps({"job_id": job["id"]}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp2, latest)
        except Exception:
            pass

    def _load_latest(self) -> None:
        latest = self.root / "latest.json"
        if not latest.exists():
            return
        try:
            jid = str(json.loads(latest.read_text(encoding="utf-8")).get("job_id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", jid or ""):
                return
            jp = self._job_dir(jid) / "job.json"
            if not jp.exists():
                return
            job = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(job, dict) or not job.get("id"):
            return
        if job.get("state") in ("queued", "running", "cancelling"):
            job["state"] = "error"
            job["error"] = "Doublage interrompu (le portail a été redémarré)."
            for st in job.get("steps") or []:
                if st.get("state") == "active":
                    st["state"] = "error"
            self._job = job
            self._save_job(job)
            return
        self._job = job

    def file_for(self, job_id: str, kind: str) -> Optional[Path]:
        jid = str(job_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-]+", jid or ""):
            return None
        job = None
        with self._lock:
            if self._job and str(self._job.get("id")) == jid:
                job = copy.deepcopy(self._job)
        if job is None:
            jp = self._job_dir(jid) / "job.json"
            if not jp.exists():
                return None
            try:
                job = json.loads(jp.read_text(encoding="utf-8"))
            except Exception:
                return None
        if kind == "original":
            p = str(job.get("source_path") or "")
        else:
            p = str((job.get("files") or {}).get(kind) or "")
        if not p:
            return None
        path = Path(p)
        return path if path.is_file() else None

    # -------------------------------------------------------------- demarrage
    def start(self, src_path, options: Optional[dict] = None) -> dict:
        options = dict(options or {})
        src = Path(src_path)
        if not src.is_file():
            raise RuntimeError("Fichier introuvable.")
        with self._lock:
            if self._job and self._job.get("state") in ("queued", "running", "cancelling"):
                raise RuntimeError("Un doublage est déjà en cours : attends la fin ou annule-le.")
            job_id = time.strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(3)
            job_dir = self._job_dir(job_id)
            job_dir.mkdir(parents=True, exist_ok=True)
            s0 = config.load_settings()
            voice_opt = options.get("voice")
            if voice_opt is None:
                voice_opt = s0.get("dub_voice") or "auto"
            sel_voice = str(voice_opt or "").strip()
            if sel_voice.lower() in ("auto", "multi", "multi-voix", "clone"):
                sel_voice = ""
            job = {
                "id": job_id,
                "name": str(options.get("name") or src.name),
                "state": "queued",
                "stage": "extract",
                "stage_label": "Mise en file du doublage…",
                "progress": 0.0,
                "steps": [{"id": sid, "label": lab, "state": "pending"} for sid, lab in STEP_DEFS],
                "engine": "",
                "engine_label": "",
                "target_language": normalize_lang(options.get("target_language")
                                                 or s0.get("dub_target_language")
                                                 or "fr") or "fr",
                "source_language": "",
                "voice_mode": "single" if sel_voice else "multi",
                "selected_voice": sel_voice,
                "lipsync": bool(options.get("lipsync") if "lipsync" in options
                                else s0.get("dub_lipsync")),
                "duration": 0.0,
                "has_video": False,
                "speakers": [],
                "segments": [],
                "warnings": [],
                "error": "",
                "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                "finished": "",
                "log": [],
                "files": {},
                "source_path": str(src),
            }
            self._job = job
            self._cancel = threading.Event()
            cancel = self._cancel
            self._save_job(job)
            self._thread = threading.Thread(
                target=self._run, args=(job, job_dir, src, options, cancel),
                name="dub-job", daemon=True)
            self._thread.start()
            return self.public_job(job)

    def cancel(self) -> bool:
        with self._lock:
            if not self._job or self._job.get("state") not in ("queued", "running"):
                return False
            self._cancel.set()
            self._job["state"] = "cancelling"
            self._job["stage_label"] = "Annulation demandée…"
            job = self._job
        self._publish(job, force=True)
        self._emit_log("Annulation du doublage demandée.")
        return True

    # -------------------------------------------------------- helpers worker
    def _log_line(self, job: dict, msg: str) -> None:
        msg = str(msg)
        with self._lock:
            logs = job.setdefault("log", [])
            logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            if len(logs) > 80:
                del logs[:-80]
        self._emit_log(msg)

    def _set_stage(self, job: dict, stage: str, label: str = "") -> None:
        with self._lock:
            job["stage"] = stage
            if label:
                job["stage_label"] = label
            for st in job["steps"]:
                if st["id"] == stage:
                    st["state"] = "active"
                elif st["id"] != "done" and st["state"] == "active":
                    st["state"] = "done"
            if stage == "done":
                for st in job["steps"]:
                    st["state"] = "done"
        self._publish(job, force=True)

    def _set_progress(self, job: dict, value: float, force: bool = False) -> None:
        with self._lock:
            job["progress"] = round(max(0.0, min(1.0, float(value))), 4)
        self._publish(job, force=force)

    def _error(self, job: dict, msg: str) -> None:
        with self._lock:
            job["state"] = "error"
            job["error"] = str(msg)
            job["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
            for st in job["steps"]:
                if st["state"] == "active":
                    st["state"] = "error"
        self._save_job(job)
        self._publish(job, force=True)

    # ------------------------------------------------------------- pipeline
    def _run(self, job: dict, job_dir: Path, src: Path, options: dict, cancel) -> None:
        started = time.time()
        try:
            _check(cancel)
            settings = config.load_settings()
            target_language = normalize_lang(options.get("target_language")
                                             or settings.get("dub_target_language")
                                             or "fr") or "fr"
            voice_opt = options.get("voice")
            if voice_opt is None:
                voice_opt = settings.get("dub_voice") or "auto"
            single_voice = str(voice_opt or "").strip()
            if single_voice.lower() in ("auto", "multi", "multi-voix", "clone"):
                single_voice = ""
            # sans moteur choisi explicitement, respecter le reglage dub_engine
            # (sinon "auto" forcait Qwen cloud des qu'une cle DashScope existait)
            engine = select_engine(settings, options.get("engine") or settings.get("dub_engine") or "auto")
            if single_voice and engine == "qwen_live":
                self._log_line(job, f"Voix unique « {single_voice} » choisie : le doublage passe "
                                    "par Qwen3-TTS local (le moteur Qwen / Alibaba LiveTranslate clone les voix lui-même).")
                engine = "local"
            if voice_opt is not None and voice_opt != options.get("voice"):
                options = dict(options)
                options["voice"] = single_voice or "auto"
            with self._lock:
                job["state"] = "running"
                job["engine"] = engine
                job["engine_label"] = ENGINE_LABELS.get(engine, engine)
                job["target_language"] = target_language
            self._log_line(job, f"Doublage lancé : « {job['name']} » — "
                                f"{job['engine_label']}.")
            self._publish(job, force=True)

            # 1) extraction audio
            self._set_stage(job, "extract", "Extraction de la piste audio…")
            self._set_progress(job, 0.02, force=True)
            media = probe_media(src)
            if not media["has_audio"] and not media["has_video"]:
                raise RuntimeError("Fichier audio/vidéo illisible (aucune piste détectée).")
            if not media["has_audio"]:
                raise RuntimeError("Ce fichier ne contient aucune piste audio à doubler.")
            wav_src = job_dir / "source_16k.wav"
            samples = extract_audio(src, wav_src, cancel)
            duration = max(float(media["duration"] or 0.0), samples.size / float(INPUT_RATE))
            if samples.size < int(INPUT_RATE * 0.5):
                raise RuntimeError("Piste audio trop courte pour être doublée.")
            with self._lock:
                job["duration"] = round(duration, 3)
                job["has_video"] = bool(media["has_video"])
            self._log_line(job, f"Audio extrait : {duration:.1f} s"
                                + (" (vidéo détectée)." if media["has_video"] else " (audio seul)."))
            # 1b) garder l'ambiance d'origine (musique, effets) : separation voix/accompagnement
            asr_samples = samples
            ref_samples: Optional[np.ndarray] = None   # voix isolees (Demucs) pour diarisation + clone
            bed_samples: Optional[np.ndarray] = None
            raw_bed = False
            sparse = False
            mix_rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
            need_sep = duration >= 15.0 and mix_rms > 0.005
            if need_sep and duration > SEP_MAX_S:
                msg = (f"Vidéo longue ({duration / 60.0:.0f} min) : séparation voix/ambiance "
                       "ignorée pour accélérer. L'audio d'origine (musique, bruitages, ambiance) "
                       "est gardé sous la VF ; les voix d'origine sont baissées pendant les répliques.")
                self._log_line(job, msg)
                with self._lock:
                    job["warnings"].append(msg)
                need_sep = False
                raw_bed = True
            # Le VAD complet n'est utile que pour decider de la separation.
            speech_mix = _clips_duration(vad_clip_timestamps(samples)) if need_sep else 0.0
            sparse_mix = speech_mix < max(2.5, 0.08 * duration)
            if need_sep and not demucs_available():
                self._log_line(job, "Séparation voix/musique indisponible (Demucs non installé) : "
                                    "l'audio d'origine est gardé sous la VF "
                                    "(voix d'origine baissées pendant les répliques).")
                need_sep = False
                raw_bed = True
            if need_sep and demucs_available():
                self._set_stage(job, "asr", "Séparation des voix et de l'ambiance…")
                self._log_line(job, "Séparation des voix et de l'ambiance (musique, effets) en cours… "
                                    "(environ 40 s par minute de vidéo)")
                self._publish(job, force=True)
                _check(cancel)
                t_sep = time.time()
                sep = separate_vocals(samples, job_dir, duration, cancel,
                                      lambda m: self._log_line(job, m))
                if sep is not None:
                    self._log_line(job, f"Séparation terminée en {time.time() - t_sep:.0f} s.")
                    bed_samples = sep["bed"]  # ambiance toujours remise sous la VF
                    # Voix isolees (sans musique ni bruitages) : meilleures
                    # empreintes de locuteur et voix clonee plus ressemblante.
                    ref_samples = sep["vocals"]
                    speech_voc = _clips_duration(vad_clip_timestamps(
                        sep["vocals"], threshold=0.06, min_silence_ms=300, pad_ms=200))
                    self._log_line(job, f"Voix isolées : {speech_voc:.1f} s détectées.")
                    if sparse_mix:
                        if speech_voc >= max(2.0, speech_mix * 1.5):
                            asr_samples = sep["vocals"]
                            sparse = True
                        else:
                            self._log_line(job, "Trop peu de voix isolées : transcription sur le mix d'origine.")
                else:
                    raw_bed = True
                    self._log_line(job, "Séparation impossible : l'audio d'origine est gardé sous la VF "
                                        "(voix d'origine baissées pendant les répliques).")
            if not need_sep and bed_samples is None and mix_rms > 0.005:
                raw_bed = True
            self._set_progress(job, 0.08, force=True)

            # 2) ecoute / transcription
            self._set_stage(job, "asr", "Écoute et transcription de toutes les voix…")
            if sparse:
                segments, lang = transcribe_audio(
                    asr_samples, settings, lambda m: self._log_line(job, m), cancel,
                    progress=lambda f: self._set_progress(job, 0.08 + 0.30 * f), sparse=True)
            else:
                segments, lang = transcribe_audio(
                    samples, settings, lambda m: self._log_line(job, m), cancel,
                    progress=lambda f: self._set_progress(job, 0.08 + 0.30 * f))
            if not segments:
                raise RuntimeError("Aucune parole détectée dans ce fichier.")
            with self._lock:
                job["source_language"] = lang
            self._log_line(job, f"{len(segments)} réplique(s) détectée(s), "
                                f"langue source : {lang or 'inconnue'}.")
            self._set_progress(job, 0.38, force=True)

            # 3) diarisation
            self._set_stage(job, "diarize", "Identification des différents locuteurs…")
            _check(cancel)
            clone_src = ref_samples if ref_samples is not None else asr_samples
            segments = diarize_segments(clone_src, segments)
            refs = build_speaker_references(clone_src, segments)
            order: list[str] = []
            for seg in segments:
                spk = seg.get("speaker") or "S1"
                if spk not in order:
                    order.append(spk)
            speakers = []
            for i, sid in enumerate(order):
                ref = refs.get(sid) or {}
                count = sum(1 for s in segments if s.get("speaker") == sid)
                speakers.append({
                    "id": sid, "label": f"Voix {i + 1}",
                    "voice": "", "cloned": False,
                    "segments": count,
                    "speech_s": float(ref.get("speech_s") or 0.0),
                })
            with self._lock:
                job["speakers"] = speakers
            self._log_line(job, f"{len(speakers)} voix distincte(s) détectée(s) : "
                                + ", ".join(f"{s['label']} ({s['segments']} répliques, "
                                            f"{s['speech_s']:.1f} s)" for s in speakers) + ".")
            self._set_progress(job, 0.46, force=True)

            # 4) traduction
            self._set_stage(job, "translate", "Traduction des répliques…")
            ensure_translate_ready(settings, lambda m: self._log_line(job, m), cancel)
            translate_segments(
                segments, lang, job["target_language"],
                str(settings.get("translate_backend") or "auto"),
                lambda m: self._log_line(job, m), cancel,
                progress=lambda f: self._set_progress(job, 0.46 + 0.16 * f))
            public_segments = [{"start": s["start"], "end": s["end"],
                                "src": s.get("text") or "", "fr": s.get("fr") or "",
                                "speaker": s.get("speaker") or "S1"} for s in segments]
            with self._lock:
                job["segments"] = public_segments
            self._set_progress(job, 0.62, force=True)

            # 5) synthese de la VF
            track: Optional[np.ndarray] = None
            if engine == "qwen_live":
                self._set_stage(job, "synth", "Doublage Qwen / Alibaba LiveTranslate (clonage multi-voix)…")
                with self._lock:
                    for st in job["steps"]:
                        if st["id"] == "synth":
                            st["label"] = "Doublage Qwen / Alibaba LiveTranslate (clonage multi-voix)"
                self._publish(job, force=True)
                try:
                    track = run_qwen_live_dub(
                        samples, job, settings, cancel,
                        lambda m: self._log_line(job, m),
                        lambda f: self._set_progress(job, 0.62 + 0.28 * f))
                except DubCancelled:
                    raise
                except Exception as exc:
                    if cancel.is_set():
                        raise DubCancelled()
                    warn = (f"Qwen / Alibaba LiveTranslate indisponible ({str(exc)[:160]}) : bascule sur le "
                            "clonage Qwen3-TTS local.")
                    with self._lock:
                        job["warnings"].append(warn)
                        job["engine"] = "local"
                        job["engine_label"] = ENGINE_LABELS["local"]
                        job["progress"] = 0.62
                        for st in job["steps"]:
                            if st["id"] == "synth":
                                st["label"] = "Clonage des voix et synthèse de la VF"
                    self._log_line(job, warn)
                    self._publish(job, force=True)
                    track = None
            if track is None:
                if engine != "local":
                    self._set_stage(job, "synth", "Clonage des voix et synthèse de la VF…")
                url = ensure_qwen_ready(settings, lambda m: self._log_line(job, m), cancel)
                track = run_local_tts(
                    job, refs, job_dir, settings, url, cancel,
                    lambda m: self._log_line(job, m),
                    lambda f: self._set_progress(job, 0.62 + 0.28 * f),
                    lambda: self._publish(job, force=True),
                    single_voice=single_voice)
            _check(cancel)
            if bed_samples is not None:
                # L'accompagnement Demucs ne contient pas de voix : on ne le baisse
                # que pendant les repliques VF reellement prononcees (pas sur toute
                # la duree du segment Whisper, qui peut etre longue et silencieuse).
                duck_spans = speech_spans(track, OUTPUT_RATE) or public_segments
                track = mix_with_bed(track, bed_samples, duck_spans, OUTPUT_RATE,
                                     base_gain=DEMUCS_BED_GAIN, duck_gain=DEMUCS_DUCK_GAIN)
                self._log_line(job, "Ambiance d'origine (musique et effets) conservée sous la VF.")
            elif raw_bed:
                bed = resample_to_rate(samples, INPUT_RATE, OUTPUT_RATE)
                track = mix_with_bed(track, bed, public_segments, OUTPUT_RATE,
                                     base_gain=RAW_BED_GAIN, duck_gain=RAW_DUCK_GAIN)
                del bed
                self._log_line(job, "Audio d'origine conservé sous la VF (musique, bruitages, ambiance ; "
                                    "voix d'origine baissées pendant les répliques).")
            dub_wav = write_wav16(job_dir / "dub.wav", normalize_peak(track, 0.98), OUTPUT_RATE)
            self._set_progress(job, 0.9, force=True)

            # 6) sous-titres + montage
            self._set_stage(job, "mux", "Montage de la VF et du lecteur vidéo…")
            vtt_fr = job_dir / "dubbed_fr.vtt"
            vtt_src = job_dir / "source.vtt"
            vtt_fr.write_text(format_vtt(public_segments, "fr"), encoding="utf-8")
            vtt_src.write_text(format_vtt(public_segments, "src"), encoding="utf-8")
            dubbed_path: Optional[Path] = None
            if media["has_video"]:
                dubbed_path = mux_video(src, dub_wav, job_dir,
                                        lambda m: self._log_line(job, m))
            plain_dubbed_path = dubbed_path
            if dubbed_path is not None and job.get("lipsync"):
                self._set_stage(job, "lipsync", "Synchronisation labiale (lip-sync)…")
                try:
                    from . import lipsync
                    synced = lipsync.run(dubbed_path, dub_wav,
                                         job_dir / "dubbed_lipsync.mp4",
                                         log=lambda m: self._log_line(job, m),
                                         cancel=lambda: bool(job.get("cancel")))
                    if synced is not None:
                        dubbed_path = synced
                except Exception as exc:
                    self._log_line(job, f"Lip-sync ignore ({exc}).")
            files = {"audio": str(dub_wav), "vtt_fr": str(vtt_fr), "vtt_src": str(vtt_src)}
            if dubbed_path is not None:
                files["dubbed"] = str(dubbed_path)
            if job.get("lipsync") and dubbed_path is not None and str(dubbed_path) != str(plain_dubbed_path):
                files["dubbed_lipsync"] = str(dubbed_path)
                if plain_dubbed_path is not None:
                    files["dubbed_plain"] = str(plain_dubbed_path)
            with self._lock:
                job["files"] = files
                job["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
                job["progress"] = 1.0
            self._set_stage(job, "done", "Prêt à regarder !")
            with self._lock:
                job["state"] = "done"
            self._save_job(job)
            self._publish(job, force=True)
            took = time.time() - started
            self._log_line(job, f"Doublage terminé en {took:.0f} s : "
                                f"{len(public_segments)} répliques, {len(speakers)} voix. "
                                "Le lecteur vidéo est ouvert dans l'interface.")
        except DubCancelled:
            with self._lock:
                job["state"] = "cancelled"
                job["stage_label"] = "Doublage annulé."
                job["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
                for st in job["steps"]:
                    if st["state"] == "active":
                        st["state"] = "error"
            self._save_job(job)
            self._publish(job, force=True)
            self._emit_log("Doublage annulé.")
        except Exception as exc:
            self._error(job, str(exc))
            self._emit_log(f"Doublage impossible : {exc}")
            try:
                self._save_job(job)
            except Exception:
                pass


# Instance partagee par le serveur (l'emetteur SSE est branche dans server.py)
MANAGER = DubManager()
