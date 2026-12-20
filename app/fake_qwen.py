"""Session de demonstration : aucun appel reseau, aucun token consomme.

Elle sert a verifier le chemin audio complet (capture loopback -> resampling ->
lecture) et l'interface avant de payer l'API. On entend un bip toutes les
3 secondes et des sous-titres factices.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

import numpy as np

from .qwen import QwenConfig

RATE = 24000


class FakeSession:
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
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._received = 0

    def start(self, timeout: float = 20.0) -> None:
        self.on_status("MODE DEMO : aucun appel a l'API Qwen, aucun token consomme.")
        self._running = True
        self._thread = threading.Thread(target=self._run, name="demo-qwen", daemon=True)
        self._thread.start()

    @property
    def is_running(self) -> bool:
        return self._running and not self._stop.is_set()

    def send_audio(self, pcm16: bytes) -> None:
        self._received += len(pcm16)
        if self._received >= 16000 * 2 * 3 and self._received - len(pcm16) < 16000 * 2 * 3:
            self.on_caption_src("This is a demo of the audio pipeline.")
            self.on_caption_fr("[démo] Ceci est un test de la chaîne audio.")
            self.on_usage({"total_tokens": 0, "demo": True})

    def wait_finished(self, timeout: float = 8.0) -> None:
        time.sleep(min(timeout, 0.1))

    def finish(self, wait: float = 8.0) -> None:
        self.close()

    def close(self) -> None:
        self._stop.set()
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        t0 = time.time()
        phrase = 0
        while not self._stop.is_set():
            time.sleep(0.1)
            if time.time() - t0 < 2.5:
                continue
            if self._received == 0:
                continue
            phrase += 1
            t0 = time.time()
            self.on_caption_fr(f"[démo] Phrase traduite n°{phrase} — la voix est un bip de test.")
            self._beep(660 + (phrase % 3) * 110)
        self.on_finished()

    def _beep(self, freq: float, dur: float = 0.4) -> None:
        n = int(RATE * dur)
        t = np.arange(n, dtype=np.float32) / RATE
        env = np.minimum(1.0, np.minimum(t / 0.02, (dur - t) / 0.05))
        wave_ = (0.25 * env * np.sin(2 * np.pi * freq * t)).astype(np.float32)
        pcm = (np.clip(wave_, -1, 1) * 32767).astype("<i2").tobytes()
        step = 4800 * 2  # 200 ms par paquet, comme Qwen
        for i in range(0, len(pcm), step):
            if self._stop.is_set():
                return
            self.on_audio(pcm[i:i + step])
