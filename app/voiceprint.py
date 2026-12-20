"""Empreinte vocale du streamer : filtrage de la musique et des autres voix.

Un modele ONNX leger (WeSpeaker ResNet34 via speakeronnx, deja installe avec
onnxruntime) transforme un extrait de 16 kHz en vecteur de voix. On compare
chaque phrase captee a l'empreinte du streamer : si la ressemblance est trop
faible, la phrase est ignoree (musique, dialogue du jeu, autre personne).

L'echantillon de reference (8 s du stream) peut contenir plusieurs voix. On le
decoupe en fenetres de 1 s, on regroupe les fenetres par voix et on garde le
groupe le plus present : c'est le streamer, qui parle le plus fort et le plus
souvent dans son propre extrait.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional

import numpy as np

RATE = 16000
WIN_S = 1.0
HOP_S = 0.5
MIN_RMS = 0.012
CLUSTER_SIM = 0.55
DEFAULT_THRESHOLD = 0.4

_cache: dict = {}
_cache_lock = threading.Lock()
_embedder = None
_embedder_lock = threading.Lock()


def _get_embedder():
    global _embedder
    with _embedder_lock:
        if _embedder is None:
            from speakeronnx import SpeakerEmbedder
            _embedder = SpeakerEmbedder("wespeaker-resnet34")
        return _embedder


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _read_wav16(path: str) -> np.ndarray:
    """Lit un WAV et renvoie du mono float32 a 16 kHz."""
    import soundfile as sf
    from scipy.signal import resample_poly

    data, rate = sf.read(path, dtype="float32")
    x = np.asarray(data, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if rate != RATE and x.size:
        x = resample_poly(x, RATE, int(rate)).astype(np.float32)
    return x


def _embed(samples: np.ndarray) -> np.ndarray:
    """Calcule l'empreinte vocale d'un extrait 16 kHz (au moins 1 s).

    Un extrait plus court que 1 s est boucle (repete) pour atteindre 1 s : le combler
    avec du silence produirait un vecteur dominate par le silence (~0 similarite avec
    toute voix), ce qui faisait rejeter tous les segments courts par le filtre.
    """
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    need = int(RATE * WIN_S)
    if x.size < need:
        if x.size == 0:
            x = np.zeros(need, dtype=np.float32)
        else:
            reps = int(np.ceil(need / x.size))
            x = np.concatenate([x] * reps)[:need]
    x = np.clip(x, -1.0, 1.0)
    v = np.asarray(_get_embedder().embed(x), dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def _windows(samples: np.ndarray) -> list[np.ndarray]:
    n = int(RATE * WIN_S)
    h = int(RATE * HOP_S)
    if samples.size < n:
        return [samples] if samples.size else []
    out = []
    for i in range(0, samples.size - n + 1, h):
        w = samples[i:i + n]
        rms = float(np.sqrt(np.mean(w.astype(np.float64) ** 2)))
        if rms >= MIN_RMS:
            out.append(w)
    return out


def _dominant_voice(samples: np.ndarray) -> Optional[np.ndarray]:
    """Trouve la voix dominante dans un extrait qui peut melanger plusieurs voix."""
    wins = _windows(samples)
    if not wins:
        return None
    vecs = [_embed(w) for w in wins]
    # energie (RMS) de chaque fenetre, pour privilegier la voix la plus forte
    # (la streamer) plutot que la plus frequente (spectateurs/jeu)
    wins_rms = [float(np.sqrt(np.mean(w.astype(np.float64) ** 2))) for w in wins]
    clusters: list[dict] = []
    for idx, v in enumerate(vecs):
        best = None
        best_sim = -1.0
        for c in clusters:
            sim = _cosine(v, c["mean"])
            if sim > best_sim:
                best_sim = sim
                best = c
        if best is not None and best_sim >= CLUSTER_SIM:
            best["vecs"].append(v)
            best["energy"] += wins_rms[idx]
            m = np.mean(best["vecs"], axis=0)
            best["mean"] = m / max(float(np.linalg.norm(m)), 1e-9)
        else:
            clusters.append({"vecs": [v], "mean": v, "energy": wins_rms[idx]})
    # on privilegie d'abord l'energie (voix la plus forte), puis le nombre de fenetres
    clusters.sort(key=lambda c: (-(c.get("energy", 0.0)), -len(c["vecs"])))
    return clusters[0]["mean"].astype(np.float32)


class Voiceprint:
    """Empreinte de la voix du streamer, avec score de ressemblance."""

    def __init__(self, vector: np.ndarray, threshold: float = DEFAULT_THRESHOLD,
                 source: str = "", windows: int = 0):
        self.vector = vector
        self.threshold = float(threshold)
        self.source = source
        self.windows = int(windows)

    def score(self, samples: np.ndarray) -> float:
        """Ressemblance (0..1) entre un extrait 16 kHz et la voix du streamer.

        Pour un extrait long, on calcule le meilleur score sur les sous-fenetres
        de 1 s (le modele WeSpeaker a besoin ~0.6 s de parole pour produire un
        score fiable ; un score moyen sur le segment entier le noie).
        """
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        n = int(RATE * WIN_S)
        if x.size >= n:
            best = max(
                _cosine(_embed(x[i:i + n]), self.vector)
                for i in range(0, x.size - n + 1, int(RATE * HOP_S))
            )
            if best > 0.0:
                return best
        return _cosine(_embed(x), self.vector)

    def is_streamer(self, samples: np.ndarray) -> bool:
        return self.score(samples) >= self.threshold


def load_voiceprint(reference_wav: str, threshold: float = DEFAULT_THRESHOLD) -> Optional[Voiceprint]:
    """Construit (ou recupere en cache) l'empreinte vocale depuis un WAV."""
    path = str(reference_wav or "").strip()
    if not path or not Path(path).exists():
        return None
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return None
    key = (path, mtime, round(float(threshold), 3))
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    x = _read_wav16(path)
    vector = _dominant_voice(x)
    if vector is None:
        return None
    vp = Voiceprint(vector, threshold=threshold, source=path, windows=len(_windows(x)))
    with _cache_lock:
        _cache.clear()
        _cache[key] = vp
    return vp
