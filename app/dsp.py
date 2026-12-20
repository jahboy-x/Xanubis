"""Traitement audio pur (sans I/O) : resampling, niveaux, anti-clic.

Tout est en numpy float32 mono. Ces fonctions sont testables hors ligne.
"""
from __future__ import annotations

import math

import numpy as np


def resample_stream(in_rate: int, out_rate: int):
    """Resampler lineaire a etat (pour du streaming bloc par bloc).

    Retourne une fonction f(bloc_float32) -> bloc float32 a out_rate.
    La position d'echantillonnage est accumulee en flottant (aucune derive sur
    la duree) et le dernier echantillon d'entree est conserve pour la suite.
    """
    step = in_rate / out_rate
    state = {"t": 0.0, "buf": np.zeros(0, dtype=np.float32)}

    def process(block: np.ndarray) -> np.ndarray:
        x = np.asarray(block, dtype=np.float32).reshape(-1)
        buf = np.concatenate([state["buf"], x]) if state["buf"].size else x
        if buf.size < 2:
            state["buf"] = buf
            return np.zeros(0, dtype=np.float32)
        n_out = int(math.floor((buf.size - 1 - state["t"]) / step)) + 1
        if n_out <= 0:
            state["buf"] = buf[-1:]
            return np.zeros(0, dtype=np.float32)
        pos = state["t"] + step * np.arange(n_out)
        i0 = np.floor(pos).astype(np.int64)
        frac = (pos - i0).astype(np.float32)
        out = buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac
        # prochaine position attendue, exprimee par rapport au nouveau debut de buffer
        state["t"] = float(pos[-1] + step - i0[-1])
        state["buf"] = buf[i0[-1]:]
        return out.astype(np.float32)

    return process


def to_int16_bytes(x: np.ndarray) -> bytes:
    """float32 [-1, 1] -> PCM 16 bits little endian (mono)."""
    y = np.clip(np.asarray(x, dtype=np.float32), -1.0, 1.0)
    return (y * 32767.0).astype("<i2").tobytes()


def int16_bytes_to_float(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def rms(x: np.ndarray) -> float:
    if x is None or x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def to_db(x: np.ndarray) -> float:
    r = rms(x)
    if r <= 1e-7:
        return -80.0
    return float(max(-80.0, 20.0 * math.log10(r)))


class ClickGuard:
    """Coupe les clics quand Chrome met la page en pause.

    Quand une page audio perd le focus / est mise en pause, WASAPI loopback
    peut rejouer en boucle les dernieres millisecondes : on entend un bourdonnement
    suivi d'un clic. On detecte un echantillon qui saute brutalement et on ajoute
    un fondu-enchainement au debut du segment.
    """

    def __init__(self, threshold: float = 0.45, delta: float = 0.35, start_at_boundary: bool = False):
        self.threshold = threshold
        self.delta = delta
        self.start_at_boundary = start_at_boundary  # True si la capture vient de demarrer (last = 0)
        self.last = 0.0

    def clean(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32)
        if x.size == 0:
            return x
        prev = np.concatenate((np.array([self.last], dtype=np.float32), x[:-1]))
        if self.start_at_boundary:
            jumps = np.zeros_like(x)
        else:
            jumps = np.abs(x - prev)
        bad = np.where((np.abs(x) > self.threshold) & (jumps > self.delta))[0]
        if bad.size:
            k = int(bad[0])
            y = x.copy()
            fade = min(480, x.size - k)  # 30 ms max
            if fade > 1:
                ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                y[k:k + fade] *= ramp
            self.last = float(y[-1])
            return y
        self.last = float(x[-1])
        return x
