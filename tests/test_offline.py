"""Tests hors ligne : resampling, protocole Qwen (faux serveur), config.

    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import json
import sys
import time
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np
import msgpack

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, dsp, translate  # noqa: E402
from app.elevenlabs import ElevenLabsConfig, ElevenLabsSession  # noqa: E402
from app.elevenlabs import build_url as build_elevenlabs_url  # noqa: E402
from app.fish import FishConfig, FishSession, build_asr_url  # noqa: E402
from app.qwen import QwenConfig, QwenSession, build_url  # noqa: E402


class TestDsp(unittest.TestCase):
    def test_resample_keeps_expected_length(self):
        rs = dsp.resample_stream(48000, 16000)
        # 1 s a 48 kHz = 3 s a 16 kHz ; il reste 1 echantillon en attente pour
        # l'interpolation. Aucune derive : total = duree exacte + au plus 1.
        blocks = [rs(np.zeros(4800, dtype=np.float32)) for _ in range(10)]
        out = np.concatenate(blocks)
        self.assertAlmostEqual(out.size, 16000, delta=1)

    def test_resample_sine_frequency(self):
        sr = 48000
        t = np.arange(sr, dtype=np.float32) / sr
        x = np.sin(2 * np.pi * 1000 * t).astype(np.float32)
        rs = dsp.resample_stream(sr, 16000)
        out = np.concatenate([rs(x[i:i + 480]) for i in range(0, sr, 480)])
        out = out[800:-800]  # on ignore les bords (bloc incomplet en fin de flux)
        spec = np.abs(np.fft.rfft(out * np.hanning(out.size)))
        peak = np.argmax(spec) * 16000 / out.size
        self.assertAlmostEqual(peak, 1000, delta=6)

    def test_int16_roundtrip(self):
        x = np.array([0.0, 0.5, -0.5, 1.0, -1.0], dtype=np.float32)
        back = dsp.int16_bytes_to_float(dsp.to_int16_bytes(x))
        self.assertTrue(np.allclose(back[:3], x[:3], atol=1e-4))

    def test_click_guard_fades_jump(self):
        g = dsp.ClickGuard()
        x = np.zeros(1600, dtype=np.float32)
        x[300:] = 0.9                      # saut brutal (clic)
        y = g.clean(x)
        self.assertLess(abs(float(y[300])), 0.1)          # le clic est adouci
        self.assertGreater(abs(float(y[1500])), 0.85)     # le signal reste intact
        self.assertLess(float(np.max(np.abs(np.diff(y)))), 0.2)  # plus de discontinuite

    def test_click_guard_passes_smooth_audio(self):
        g = dsp.ClickGuard()
        t = np.arange(1600, dtype=np.float32) / 16000
        x = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        y = g.clean(x)
        self.assertTrue(np.allclose(x, y))


class TestConfig(unittest.TestCase):
    def test_session_update_38_with_clone_and_hotwords(self):
        cfg = QwenConfig(api_key="k", workspace_id="ws", hotwords={"Elden Ring": "Elden Ring"})
        s = cfg.session_update()
        self.assertEqual(s["output_modalities"], ["text", "audio"])
        self.assertEqual(s["translation"]["language"], "fr")
        self.assertEqual(s["translation"]["corpus"]["phrases"], {"Elden Ring": "Elden Ring"})
        self.assertTrue(s["enable_voice_clone"])
        self.assertEqual(s["voice_clone_options"]["frequency"], "once")
        self.assertEqual(s["audio"]["output"]["voice"], "default")
        self.assertNotIn("modalities", s)

    def test_session_update_35(self):
        cfg = QwenConfig(api_key="k", workspace_id="ws", model="qwen3.5-livetranslate-flash-realtime")
        s = cfg.session_update()
        self.assertEqual(s["modalities"], ["text", "audio"])
        self.assertIn("input_audio_transcription", s)
        self.assertEqual(s["sample_rate"], 16000)

    def test_build_url(self):
        self.assertEqual(
            build_url("singapore", "llm-abc"),
            "wss://llm-abc.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime"
            "?model=qwen3.8-livetranslate-flash-realtime",
        )
        self.assertEqual(
            build_url("singapore", ""),
            "wss://dashscope-intl.aliyuncs.com/api-ws/v1/realtime"
            "?model=qwen3.8-livetranslate-flash-realtime",
        )
        self.assertEqual(
            build_url("beijing", ""),
            "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
            "?model=qwen3.8-livetranslate-flash-realtime",
        )
        override = "wss://llm-x.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime"
        self.assertEqual(build_url("singapore", "", override=override),
                         override + "?model=qwen3.8-livetranslate-flash-realtime")

    def test_env_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("# commentaire\nDASHSCOPE_API_KEY=old\n", encoding="utf-8")
            config.write_env({"DASHSCOPE_API_KEY": "new"}, path=p)
            self.assertEqual(config.read_env(p)["DASHSCOPE_API_KEY"], "new")
            self.assertIn("# commentaire", p.read_text(encoding="utf-8"))


class FakeWS:
    """Faux serveur Qwen : verifie les events envoyes et repond comme la doc."""

    def __init__(self, greet=True):
        self.sent = []
        self.inbox = ([json.dumps({"type": "session.created", "session": {"id": "sess_test"}})]
                      if greet else [])
        self._sent = threading.Condition()
        self._recv = threading.Condition()
        self.closed = False
        self.ready = threading.Event()  # pose quand session.updated est envoye
        self.translated = False

    def inject(self, ev: dict) -> None:
        """Envoie un evenement serveur (comme le ferait Qwen)."""
        self._push(ev)

    def send(self, raw):
        ev = json.loads(raw)
        with self._sent:
            self.sent.append(ev)
            if ev["type"] == "input_audio_buffer.append":
                # une fois 0.5 s d'audio recu, on "traduit" (une seule fois)
                audio_bytes = sum(len(base64.b64decode(e["audio"])) for e in self.sent
                                  if e["type"] == "input_audio_buffer.append")
                if audio_bytes >= 16000 and not self.translated:
                    self.translated = True
                    self._push({"type": "response.audio_transcript.delta", "item_id": "i1", "delta": "Bonjour "})
                    self._push({"type": "response.audio_transcript.delta", "item_id": "i1", "delta": "à tous"})
                    self._push({"type": "response.audio.delta", "delta": base64.b64encode(b"\x01\x00" * 2400).decode()})
                    self._push({"type": "response.audio_transcript.done", "item_id": "i1", "transcript": "Bonjour à tous"})
                    self._push({"type": "response.done", "response": {"status": "completed",
                               "usage": {"total_tokens": 42, "input_tokens_details": {"audio_tokens": 40}}}})
            elif ev["type"] == "session.update":
                self._push({"type": "session.updated", "session": {"id": "s"}})
                self.ready.set()
            elif ev["type"] == "session.finish":
                self._push({"type": "session.finished"})

    def _push(self, ev):
        with self._recv:
            self.inbox.append(json.dumps(ev))
            self._recv.notify_all()

    def recv(self):  # noqa: D401 - imite WebSocket.recv()
        import websocket

        end = time.time() + 0.5
        while time.time() < end:
            with self._recv:
                if self.inbox:
                    return self.inbox.pop(0)
            if self.closed:
                return ""
            time.sleep(0.002)
        raise websocket.WebSocketTimeoutException("fake recv timeout")

    def close(self):
        with self._recv:
            self.closed = True
            self._recv.notify_all()


class TestQwenProtocol(unittest.TestCase):
    def test_full_session(self):
        fake = FakeWS()
        audio_out = []
        captions = []
        usage = []
        s = QwenSession(
            QwenConfig(api_key="k", workspace_id="ws"),
            on_audio=audio_out.append,
            on_caption_fr=captions.append,
            on_usage=usage.append,
        )
        # on court-circuite create_connection
        import app.qwen as q
        orig = q.websocket.create_connection
        q.websocket.create_connection = lambda *a, **k: fake
        try:
            threading.Thread(target=s.start, kwargs={"timeout": 5}, daemon=True).start()
            self.assertTrue(fake.ready.wait(3), "session.update jamais recu")
            self.assertTrue(s._ready.wait(3), "session.updated jamais traite")
            self.assertTrue(s.is_running)
            self.assertEqual(fake.sent[0]["type"], "session.update")
            self.assertEqual(fake.sent[0]["session"]["translation"]["language"], "fr")
            for _ in range(20):
                s.send_audio(b"\x00\x00" * 800)
            s.wait_finished(2)
            self.assertEqual(captions[-1], "Bonjour à tous")
            self.assertEqual(len(audio_out), 1)
            self.assertEqual(len(audio_out[0]), 4800)  # 2400 echantillons PCM16 = 100 ms a 24 kHz
            self.assertEqual(usage[-1]["total_tokens"], 42)
            s.finish(wait=2)
            self.assertIn({"type": "session.finish"}, fake.sent)
        finally:
            q.websocket.create_connection = orig

    def test_server_error_surfaces(self):
        fake = FakeWS()
        errs = []
        s = QwenSession(QwenConfig(api_key="k", workspace_id="ws"), on_error=errs.append)
        import app.qwen as q
        orig = q.websocket.create_connection
        q.websocket.create_connection = lambda *a, **k: fake
        try:
            threading.Thread(target=s.start, kwargs={"timeout": 5}, daemon=True).start()
            self.assertTrue(fake.ready.wait(3))
            fake.inject({"type": "error", "error": {"code": "invalid_value", "message": "bad"}})
            for _ in range(100):
                if errs:
                    break
                time.sleep(0.02)
            s.close()
        finally:
            q.websocket.create_connection = orig
        self.assertTrue(any("invalid_value" in e for e in errs))


class TestAudioRing(unittest.TestCase):
    def test_ring_keeps_last_seconds(self):
        from app.engine import AudioRing
        r = AudioRing(seconds=1.0, rate=1000)
        for i in range(5):
            r.write_pcm16(np.full(400, i, dtype="<i2").tobytes())
        data = np.frombuffer(r.snapshot_pcm16(), dtype="<i2")
        self.assertEqual(data.size, 1000)
        self.assertEqual(int(data[-1]), 4)


class TestElevenLabsConfig(unittest.TestCase):
    def test_build_url(self):
        u = build_elevenlabs_url("fr", "en", "voice123", "eleven_flash_v2_5")
        self.assertTrue(u.startswith("wss://api.elevenlabs.io/v1/translation/realtime?"))
        self.assertIn("target_language=fr", u)
        self.assertIn("source_language=en", u)
        self.assertIn("voice_id=voice123", u)
        self.assertIn("tts_model_id=eleven_flash_v2_5", u)

    def test_build_url_minimal_and_override(self):
        u = build_elevenlabs_url("fr")
        self.assertIn("target_language=fr", u)
        self.assertNotIn("source_language", u)
        self.assertNotIn("voice_id", u)
        self.assertIn("tts_model_id=eleven_v4_turbo", u)
        o = build_elevenlabs_url("fr", "en", "v", override="wss://proxy.local/rt")
        self.assertTrue(o.startswith("wss://proxy.local/rt?"))


class FakeElevenLabsWS:
    """Faux serveur ElevenLabs : verifie les chunks envoyes et repond comme la doc."""

    def __init__(self):
        self.sent = []
        self.inbox = []
        self.closed = False
        self.done = False
        self._recv = threading.Condition()

    def send(self, raw):
        ev = json.loads(raw)
        self.sent.append(ev)
        if ev.get("type") == "input_audio_chunk" and ev.get("audio"):
            total = sum(len(base64.b64decode(e["audio"])) for e in self.sent
                        if e.get("type") == "input_audio_chunk" and e.get("audio"))
            if total >= 16000 and not self.done:
                self.done = True
                self._push({"type": "partial_transcript", "text": "Hello e"})
                self._push({"type": "final_transcript", "text": "Hello everyone"})
                self._push({"type": "translation", "text": "Bonjour à tous"})
                self._push({"type": "audio", "audio": base64.b64encode(b"\x01\x00" * 2400).decode()})

    def _push(self, ev):
        with self._recv:
            self.inbox.append(json.dumps(ev))
            self._recv.notify_all()

    def recv(self):  # noqa: D401 - imite WebSocket.recv()
        import websocket

        end = time.time() + 0.5
        while time.time() < end:
            with self._recv:
                if self.inbox:
                    return self.inbox.pop(0)
            if self.closed:
                return ""
            time.sleep(0.002)
        raise websocket.WebSocketTimeoutException("fake recv timeout")

    def close(self):
        with self._recv:
            self.closed = True
            self._recv.notify_all()


class TestElevenLabsProtocol(unittest.TestCase):
    def test_full_session(self):
        fake = FakeElevenLabsWS()
        audio_out = []
        fr = []
        src = []
        s = ElevenLabsSession(
            ElevenLabsConfig(api_key="k", voice_id="v1"),
            on_audio=audio_out.append,
            on_caption_fr=fr.append,
            on_caption_src=src.append,
        )
        import app.elevenlabs as el
        orig = el.websocket.create_connection
        el.websocket.create_connection = lambda *a, **k: fake
        try:
            s.start(timeout=3)
            self.assertTrue(s.is_running)
            self.assertIn("target_language=fr", s.url)
            self.assertIn("voice_id=v1", s.url)
            for _ in range(20):
                s.send_audio(b"\x00\x00" * 800)
            for _ in range(100):
                if audio_out and fr:
                    break
                time.sleep(0.02)
            self.assertEqual(fr[-1], "Bonjour à tous")
            self.assertEqual(src[-1], "Hello everyone")
            self.assertEqual(len(audio_out[0]), 4800)  # 2400 echantillons PCM16
            s.finish(wait=1)
        finally:
            el.websocket.create_connection = orig

    def test_error_surfaces(self):
        fake = FakeElevenLabsWS()
        errs = []
        s = ElevenLabsSession(ElevenLabsConfig(api_key="k"), on_error=errs.append)
        import app.elevenlabs as el
        orig = el.websocket.create_connection
        el.websocket.create_connection = lambda *a, **k: fake
        try:
            s.start(timeout=3)
            fake._push({"type": "error", "error": {"message": "invalid voice_id"}})
            for _ in range(100):
                if errs:
                    break
                time.sleep(0.02)
            s.close()
        finally:
            el.websocket.create_connection = orig
        self.assertTrue(any("invalid voice_id" in e for e in errs))


class TestLocalEngine(unittest.TestCase):
    def test_config_defaults(self):
        from app.local import DEFAULT_WHISPER_MODEL, LocalConfig
        cfg = LocalConfig()
        self.assertEqual(cfg.target_language, "fr")
        self.assertEqual(cfg.whisper_model, DEFAULT_WHISPER_MODEL)
        self.assertEqual(cfg.tts_engine, "auto")
        self.assertEqual(cfg.device, "auto")

    def test_segmenter_ignores_silence(self):
        from app.local import INPUT_RATE, StreamSegmenter
        seg = StreamSegmenter()
        out = seg.push(np.zeros(INPUT_RATE, dtype=np.float32))
        self.assertEqual(out, [])

    def test_segmenter_cuts_on_silence(self):
        from app.local import INPUT_RATE, StreamSegmenter
        seg = StreamSegmenter()
        speech = np.full(INPUT_RATE, 0.5, dtype=np.float32)     # 1 s de "voix"
        silence = np.zeros(INPUT_RATE, dtype=np.float32)        # 1 s de silence
        self.assertEqual(seg.push(speech), [])
        out = seg.push(silence)
        self.assertEqual(len(out), 1)
        self.assertGreater(out[0].size, INPUT_RATE * 0.4)

    def test_segmenter_flush_returns_pending(self):
        from app.local import INPUT_RATE, StreamSegmenter
        seg = StreamSegmenter()
        seg.push(np.full(INPUT_RATE, 0.5, dtype=np.float32))
        out = seg.flush()
        self.assertEqual(len(out), 1)

    def test_segmenter_handles_partial_frames(self):
        from app.local import StreamSegmenter
        seg = StreamSegmenter()
        # poussee en petits morceaux : aucune erreur, le reste est conserve
        for _ in range(20):
            seg.push(np.full(100, 0.5, dtype=np.float32))
        self.assertEqual(seg.push(np.zeros(16000, dtype=np.float32)).__len__(), 1)

    def test_input_ring_keeps_last_samples(self):
        from app.engine import InputRing
        ring = InputRing(seconds=1.0, rate=100)
        ring.write(np.arange(160, dtype=np.float32))
        snap = ring.snapshot(0.5)
        self.assertEqual(snap.size, 50)
        self.assertEqual(float(snap[0]), 110.0)
        self.assertEqual(float(snap[-1]), 159.0)
        ring.clear()
        self.assertEqual(ring.snapshot(1.0).size, 0)

    def test_voice_capture_collects_and_cancels(self):
        from app.engine import VoiceCapture
        cap = VoiceCapture(0.2, rate=100)
        cap.feed(np.ones(60, dtype=np.float32))
        self.assertTrue(cap.done)
        data = cap.wait(0.1)
        self.assertEqual(data.size, cap.need)
        other = VoiceCapture(1.0, rate=100)
        other.cancel()
        self.assertTrue(other.cancelled)
        self.assertTrue(other.done)
        self.assertEqual(other.wait(0.1).size, 0)

    def test_local_set_voice_replaces_reference(self):
        from app.local import LocalConfig, LocalSession
        sess = LocalSession(LocalConfig(reference_wav="a.wav", reference_ref_text="ancien",
                                        qwen_voice="ancien"))
        sess.set_voice("nouveau", "b.wav", "")
        self.assertEqual(sess.cfg.qwen_voice, "nouveau")
        self.assertEqual(sess.cfg.reference_wav, "b.wav")
        # le texte de reference de l'ancien streamer ne doit pas rester
        self.assertEqual(sess.cfg.reference_ref_text, "")
        self.assertFalse(sess._qwen_voice_ready)
        self.assertEqual(sess._tts_kind, "")


if __name__ == "__main__":
    unittest.main()
