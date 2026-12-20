"""Tests hors ligne du doublage multi-voix (sans ffmpeg, sans GPU, sans cle API).

    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, dub  # noqa: E402
from app import local as local_mod  # noqa: E402


class TestDubPures(unittest.TestCase):
    def test_parse_range(self):
        self.assertEqual(dub.parse_range("bytes=0-99", 1000), (0, 99))
        self.assertEqual(dub.parse_range("bytes=500-", 1000), (500, 999))
        self.assertEqual(dub.parse_range("bytes=-100", 1000), (900, 999))
        self.assertEqual(dub.parse_range("bytes=0-5000", 1000), (0, 999))
        self.assertEqual(dub.parse_range("bytes=0-0", 1000), (0, 0))
        self.assertEqual(dub.parse_range("bytes=0-1, 4-5", 1000), (0, 1))
        self.assertIsNone(dub.parse_range("bytes=1000-", 1000))
        self.assertIsNone(dub.parse_range("bytes=5-2", 1000))
        self.assertIsNone(dub.parse_range("bytes=abc-", 1000))
        self.assertIsNone(dub.parse_range("bytes=-", 1000))
        self.assertIsNone(dub.parse_range("bytes=-0", 1000))
        self.assertIsNone(dub.parse_range("items=0-1", 1000))
        self.assertIsNone(dub.parse_range("", 1000))
        self.assertIsNone(dub.parse_range("bytes=0-10", 0))

    def test_vtt_format_and_timestamps(self):
        self.assertEqual(dub.format_vtt_ts(0.0), "00:00:00.000")
        self.assertEqual(dub.format_vtt_ts(1.5), "00:00:01.500")
        self.assertEqual(dub.format_vtt_ts(3661.1234), "01:01:01.123")
        segs = [
            {"start": 0.0, "end": 1.5, "text": "Hello", "fr": "Bonjour"},
            {"start": 1.5, "end": 3.25, "text": "A --> B\n\nC", "fr": "A -> B"},
            {"start": 3.5, "end": 4.0, "text": "x", "fr": ""},
        ]
        vtt = dub.format_vtt(segs, "fr")
        self.assertTrue(vtt.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:00.000 --> 00:00:01.500\nBonjour", vtt)
        self.assertIn("00:00:01.500 --> 00:00:03.250\nA -> B", vtt)
        self.assertNotIn("00:00:03.500", vtt)  # texte vide ignore
        src = dub.format_vtt(segs, "src")
        self.assertIn("A -> B\nC", src)  # fleche neutralisee + lignes vides reduites
        self.assertNotIn("A --> B", src)

    def test_select_engine(self):
        self.assertEqual(dub.select_engine({"api_key": ""}), "local")
        self.assertEqual(dub.select_engine({"api_key": ""}, "qwen_live"), "local")
        self.assertEqual(dub.select_engine({"api_key": "sk-test"}), "qwen_live")
        self.assertEqual(dub.select_engine({"api_key": "sk-test"}, "local"), "local")
        self.assertEqual(dub.select_engine({"api_key": "sk-test"}, "qwen_live"), "qwen_live")
        self.assertEqual(dub.select_engine({"api_key": "", "dub_engine": "local"}), "local")

    def test_fit_pcm_to_slot(self):
        pcm = b"\x00\x00" * (2 * dub.OUTPUT_RATE)  # 2 s a 24 kHz
        calls = []

        def fake_speed(p, rate=24000, tempo=1.15):
            calls.append((rate, tempo))
            return b"SPED"

        with patch.object(local_mod, "_speed_pcm16", fake_speed):
            self.assertIs(dub.fit_pcm_to_slot(pcm, dub.OUTPUT_RATE, 3.0), pcm)
            self.assertIs(dub.fit_pcm_to_slot(pcm, dub.OUTPUT_RATE, 2.5), pcm)
            self.assertIs(dub.fit_pcm_to_slot(pcm, dub.OUTPUT_RATE, 0.2), pcm)
            self.assertEqual(calls, [])
            out = dub.fit_pcm_to_slot(pcm, dub.OUTPUT_RATE, 1.0)
            self.assertEqual(out, b"SPED")
            self.assertEqual(calls[0][0], dub.OUTPUT_RATE)
            self.assertAlmostEqual(calls[0][1], dub.MAX_SEGMENT_FIT_TEMPO, places=6)
        self.assertEqual(dub.fit_pcm_to_slot(b"", 24000, 1.0), b"")

    def test_mix_dub_audio_places_segments_and_limits_peak(self):
        rate = 1000
        one = np.full(500, 10000, dtype="<i2").tobytes()  # 0,5 s a 10000
        track = dub.mix_dub_audio(2.0, [(0.5, one)], rate)
        self.assertEqual(track.size, 2000)
        self.assertTrue(np.all(track[:500] == 0.0))
        self.assertTrue(np.all(track[1000:] == 0.0))
        mid = track[520:990]
        self.assertGreater(float(np.mean(mid)), 0.28)
        self.assertLess(float(abs(track[500])), float(mid[0]))  # fondu d'entree
        # deux repliques fortes au meme endroit : le mixeur limite le pic (pas d'ecretage)
        loud = np.full(2000, 32767, dtype="<i2").tobytes()
        mixed = dub.mix_dub_audio(2.0, [(0.0, loud), (0.0, loud)], rate)
        self.assertLessEqual(float(np.max(np.abs(mixed))), 0.9801)
        # segment hors timeline ignore, audio vide ignore
        self.assertEqual(float(np.max(np.abs(dub.mix_dub_audio(1.0, [(5.0, loud), (0.0, b"")], rate)))), 0.0)

    def test_speech_spans_and_demucs_bed_ducking(self):
        rate = 1000
        track = np.zeros(6000, dtype=np.float32)              # 6 s
        track[500:1500] = 0.5                                 # VF de 0,5 s a 1,5 s
        spans = dub.speech_spans(track, rate)
        self.assertEqual(len(spans), 1)
        self.assertAlmostEqual(spans[0]["start"], 0.50, delta=0.021)
        self.assertAlmostEqual(spans[0]["end"], 1.50, delta=0.021)
        self.assertEqual(dub.speech_spans(np.zeros(100, dtype=np.float32), rate), [])
        # ambiance Demucs : baissee sous la VF, pas dans le reste d'un long segment
        bed = np.full(6000, 0.2, dtype=np.float32)
        segs = [{"start": 0.5, "end": 5.5}]                 # segment Whisper tres long
        old = dub.mix_with_bed(track.copy(), bed, segs, rate)
        new = dub.mix_with_bed(track.copy(), bed, spans, rate,
                               base_gain=dub.DEMUCS_BED_GAIN, duck_gain=dub.DEMUCS_DUCK_GAIN)
        self.assertAlmostEqual(float(old[3500]), 0.2 * 0.22, places=3)   # ancien : ambiance quasi eteinte
        self.assertAlmostEqual(float(new[3500]), 0.2 * dub.DEMUCS_BED_GAIN, places=3)
        self.assertAlmostEqual(float(new[1000]), 0.5 + 0.2 * dub.DEMUCS_DUCK_GAIN, places=3)
        self.assertGreater(float(new[3500]), 3.0 * float(old[3500]))

    def test_upload_helpers(self):
        base, ext = dub.safe_upload_name("Ma Vidéo.MP4")
        self.assertEqual((base, ext), ("Ma Vidéo.MP4", ".mp4"))
        self.assertEqual(dub.safe_upload_name("film.MKV")[1], ".mkv")
        for bad in ("virus.exe", "sans_extension", "script.ps1"):
            with self.assertRaises(ValueError):
                dub.safe_upload_name(bad)
        self.assertTrue(dub.is_url("https://www.youtube.com/watch?v=abc"))
        self.assertFalse(dub.is_url("C:\\video.mp4"))
        self.assertFalse(dub.is_url("file:///C:/video.mp4"))
        self.assertFalse(dub.is_url("javascript:alert(1)"))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, shown = dub.new_upload_path(root, "demo 01.webm")
            self.assertEqual(shown, "demo 01.webm")
            self.assertEqual(path.parent, root / "uploads")
            self.assertEqual(path.suffix.lower(), ".webm")
            self.assertRegex(path.name, r"^\d{8}_\d{6}_[0-9a-f]{8}\.webm$")
            path.write_bytes(b"data")
            self.assertEqual(dub.resolve_upload(root, path.name), path)
            self.assertIsNone(dub.resolve_upload(root, "../config.json"))
            self.assertIsNone(dub.resolve_upload(root, "uploads/" + path.name))
            self.assertIsNone(dub.resolve_upload(root, "missing.mp4"))
            self.assertIsNone(dub.resolve_upload(root, ""))


class TestDiarisation(unittest.TestCase):
    def test_diarize_and_references(self):
        rate = 1000
        x = np.zeros(4000, dtype=np.float32)
        x[0:1000] = 0.5      # voix A
        x[1000:2000] = -0.5  # voix B
        x[2000:3000] = 0.5   # voix A
        x[3000:4000] = -0.5  # voix B
        segs = [
            {"start": 0.0, "end": 1.0, "text": "one"},
            {"start": 1.0, "end": 2.0, "text": "two"},
            {"start": 2.0, "end": 3.0, "text": "three"},
            {"start": 3.0, "end": 4.0, "text": "four"},
        ]
        self.assertEqual(dub._cosine([1.0, 0.0], [0.0, 1.0]), 0.0)
        self.assertAlmostEqual(dub._cosine([1.0, 0.0], [2.0, 0.0]), 1.0)

        def fake_embed(clip):
            s = float(np.mean(clip))
            return np.array([1.0, 0.0], dtype=np.float32) if s > 0 else np.array([0.0, 1.0], dtype=np.float32)

        out = dub.diarize_segments(x, segs, rate, embed_fn=fake_embed)
        self.assertEqual([s["speaker"] for s in out], ["S1", "S2", "S1", "S2"])
        self.assertEqual([s["text"] for s in out], ["one", "two", "three", "four"])
        self.assertNotIn("speaker", segs[0])  # les segments d'origine ne sont pas modifies

        refs = dub.build_speaker_references(x, out, rate=rate, max_s=12.0)
        self.assertEqual(set(refs), {"S1", "S2"})
        # 2 extraits de 1 s + petites marges de 0,03 s de chaque cote
        self.assertAlmostEqual(refs["S1"]["speech_s"], 2.09, delta=0.03)
        self.assertEqual(refs["S1"]["ref_text"], "one three")
        self.assertEqual(refs["S2"]["ref_text"], "two four")
        self.assertEqual(refs["S1"]["segments"], 2)
        # limite de duree : un seul extrait d'environ 1 s par locuteur
        short = dub.build_speaker_references(x, out, rate=rate, max_s=1.2)
        self.assertLessEqual(short["S1"]["speech_s"], 1.3)
        self.assertEqual(short["S1"]["segments"], 1)

        # silence total -> repli sur un locuteur unique (pas de plantage)
        quiet = dub.diarize_segments(np.zeros(4000, dtype=np.float32), segs, rate, embed_fn=fake_embed)
        self.assertEqual({s["speaker"] for s in quiet}, {"S1"})

        # nombre de locuteurs plafonne : tout reste dans un seul groupe
        forced = dub.diarize_segments(x, segs, rate, embed_fn=fake_embed, max_speakers=1)
        self.assertEqual({s["speaker"] for s in forced}, {"S1"})


class TestDubManager(unittest.TestCase):
    """Pipeline complet du manager avec toutes les etapes lourdes simulees."""

    def _make_settings(self, **over):
        s = {
            "provider": "local", "api_key": "", "dub_engine": "auto",
            "dub_target_language": "de", "dub_voice": "auto",
            "target_language": "fr", "translate_backend": "auto",
            "dub_asr_model": "auto",
        }
        s.update(over)
        return s

    def _run_job(self, mgr, src, options):
        job = mgr.start(src, options)
        state = None
        for _ in range(200):
            st = mgr.status()
            state = st["job"]["state"]
            if state in ("done", "error", "cancelled"):
                break
            time.sleep(0.05)
        return job, mgr.status()["job"], state

    def test_full_pipeline_local_single_voice_and_restore(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "dubs"
            src = Path(d) / "sample.mp4"
            src.write_bytes(b"\x00" * 64)
            calls = {}
            settings = self._make_settings()

            def fake_extract(path, wav_out, cancel=None):
                calls["extract"] = str(path)
                return np.zeros(dub.INPUT_RATE * 2, dtype=np.float32)

            def fake_transcribe(samples, st, log, cancel=None, progress=None):
                if progress:
                    progress(1.0)
                return ([{"start": 0.0, "end": 1.0, "text": "hello"},
                         {"start": 1.0, "end": 2.0, "text": "world"}], "en")

            def fake_diarize(samples, segments, rate=dub.INPUT_RATE, embed_fn=None):
                out = []
                for i, s in enumerate(segments):
                    it = dict(s)
                    it["speaker"] = "S1" if i == 0 else "S2"
                    out.append(it)
                return out

            def fake_refs(samples, segments, rate=dub.INPUT_RATE, max_s=12.0):
                return {"S1": {"samples": np.zeros(dub.INPUT_RATE), "speech_s": 1.0,
                               "segments": 1, "ref_text": "hello"},
                        "S2": {"samples": np.zeros(dub.INPUT_RATE), "speech_s": 1.0,
                               "segments": 1, "ref_text": "world"}}

            def fake_translate(segments, source_lang, target, backend, log, cancel=None, progress=None):
                calls["translate"] = (source_lang, target, backend)
                for s in segments:
                    s["fr"] = "FR:" + s["text"]
                if progress:
                    progress(1.0)

            def fake_local_tts(job, refs, job_dir, st, url, cancel, log, progress, publish,
                               single_voice=""):
                calls["local_tts"] = {"single_voice": single_voice, "url": url,
                                      "target": job["target_language"], "voice_mode": job.get("voice_mode")}
                progress(1.0)
                publish()
                return np.zeros(dub.OUTPUT_RATE, dtype=np.float32)

            def fake_mux(src_path, dub_wav, job_dir, log=None):
                calls["mux"] = (str(src_path), str(dub_wav))
                out = Path(job_dir) / "dubbed.mp4"
                out.write_bytes(b"mp4")
                return out

            mgr = dub.DubManager(root=root)
            with patch.object(config, "load_settings", return_value=settings), \
                 patch.object(dub, "probe_media", return_value={"duration": 2.0, "has_video": True, "has_audio": True}), \
                 patch.object(dub, "extract_audio", fake_extract), \
                 patch.object(dub, "transcribe_audio", fake_transcribe), \
                 patch.object(dub, "diarize_segments", fake_diarize), \
                 patch.object(dub, "build_speaker_references", fake_refs), \
                 patch.object(dub, "ensure_translate_ready", lambda *a, **k: None), \
                 patch.object(dub, "translate_segments", fake_translate), \
                 patch.object(dub, "ensure_qwen_ready", lambda *a, **k: "http://127.0.0.1:1"), \
                 patch.object(dub, "run_local_tts", fake_local_tts), \
                 patch.object(dub, "mux_video", fake_mux):
                started, job, state = self._run_job(
                    mgr, src, {"target_language": "es", "voice": "itsky", "engine": "auto"})

            self.assertEqual(state, "done", job.get("error"))
            self.assertEqual(started["state"], "queued")
            self.assertEqual(job["engine"], "local")
            self.assertIn("Qwen3-TTS", job["engine_label"])
            self.assertEqual(job["target_language"], "es")
            self.assertEqual(job["source_language"], "en")
            self.assertEqual(job["voice_mode"], "single")
            self.assertEqual(job["selected_voice"], "itsky")
            self.assertTrue(job["has_video"])
            self.assertEqual(calls["local_tts"]["single_voice"], "itsky")
            self.assertEqual(calls["local_tts"]["target"], "es")
            self.assertEqual(calls["translate"], ("en", "es", "auto"))
            self.assertEqual([s["id"] for s in job["speakers"]], ["S1", "S2"])
            self.assertEqual(job["segments"][0]["fr"], "FR:hello")
            self.assertEqual([s["state"] for s in job["steps"]], ["done"] * len(dub.STEP_DEFS))
            self.assertEqual(job["progress"], 1.0)
            # medias exposes sans chemins locaux
            self.assertNotIn("source_path", job)
            self.assertNotIn("files", job)
            media = job["media"]
            jid = job["job_id"]
            self.assertIn(f"/api/dub/media?job={jid}&kind=original", media["original_url"])
            self.assertIn(f"/api/dub/media?job={jid}&kind=dubbed", media["dubbed_url"])
            self.assertIn(f"kind=vtt_fr", media["vtt_fr_url"])
            self.assertTrue(media["dubbed_is_video"])
            self.assertTrue(Path(dub.MANAGER.root / "uploads").exists())  # sanity global manager intact
            self.assertEqual(mgr.file_for(jid, "original").resolve(), src.resolve())
            self.assertEqual(mgr.file_for(jid, "dubbed").resolve(), (root / jid / "dubbed.mp4").resolve())
            self.assertEqual(mgr.file_for(jid, "audio").resolve(), (root / jid / "dub.wav").resolve())
            self.assertIsNone(mgr.file_for(jid, "../x"))
            self.assertIsNone(mgr.file_for("../../etc", "original"))
            vtt = (root / jid / "dubbed_fr.vtt").read_text(encoding="utf-8")
            self.assertIn("FR:hello", vtt)
            saved = json.loads((root / jid / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "done")
            self.assertTrue(saved["source_path"])
            # restauration apres redemarrage : le dernier doublage est retrouve
            again = dub.DubManager(root=root)
            st = again.status()
            self.assertEqual(st["job"]["job_id"], jid)
            self.assertFalse(st["busy"])
            self.assertIsNotNone(again.file_for(jid, "dubbed"))

    def test_defaults_multi_voice_and_wav_audio_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "dubs"
            src = Path(d) / "podcast.mp3"
            src.write_bytes(b"\x00" * 32)
            calls = {}
            settings = self._make_settings(dub_target_language="de", dub_voice="auto")

            def fake_local_tts(job, refs, job_dir, st, url, cancel, log, progress, publish,
                               single_voice=""):
                calls["single_voice"] = single_voice
                return np.zeros(dub.OUTPUT_RATE, dtype=np.float32)

            def fake_translate(segments, source_lang, target, backend, log, cancel=None, progress=None):
                calls["target"] = target
                for s in segments:
                    s["fr"] = "ok"

            mgr = dub.DubManager(root=root)
            with patch.object(config, "load_settings", return_value=settings), \
                 patch.object(dub, "probe_media", return_value={"duration": 1.0, "has_video": False, "has_audio": True}), \
                 patch.object(dub, "extract_audio", lambda p, w, cancel=None: np.zeros(dub.INPUT_RATE, dtype=np.float32)), \
                 patch.object(dub, "transcribe_audio", lambda *a, **k: ([{"start": 0.0, "end": 0.8, "text": "hi"}], "fr")), \
                 patch.object(dub, "diarize_segments", lambda x, segs, *a, **k: [dict(segs[0], speaker="S1")]), \
                 patch.object(dub, "build_speaker_references", lambda *a, **k: {}), \
                 patch.object(dub, "ensure_translate_ready", lambda *a, **k: None), \
                 patch.object(dub, "translate_segments", fake_translate), \
                 patch.object(dub, "ensure_qwen_ready", lambda *a, **k: "http://127.0.0.1:1"), \
                 patch.object(dub, "run_local_tts", fake_local_tts), \
                 patch.object(dub, "mux_video", side_effect=AssertionError("pas de montage pour un audio")):
                _, job, state = self._run_job(mgr, src, {})

            self.assertEqual(state, "done", job.get("error"))
            self.assertEqual(job["target_language"], "de")       # reglage dub_target_language
            self.assertEqual(job["voice_mode"], "multi")
            self.assertEqual(calls["single_voice"], "")
            self.assertEqual(calls["target"], "de")
            self.assertFalse(job["has_video"])
            self.assertFalse(job["media"]["dubbed_is_video"])
            self.assertTrue(job["media"]["audio_url"])
            self.assertIn("kind=audio", job["media"]["dubbed_url"])  # repli sur la VF audio

    def test_cancel_and_busy(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "dubs"
            src = Path(d) / "slow.mp4"
            src.write_bytes(b"\x00" * 16)
            entered = threading.Event()
            release = threading.Event()
            settings = self._make_settings()

            def slow_extract(path, wav_out, cancel=None):
                entered.set()
                release.wait(3.0)
                dub._check(cancel)
                return np.zeros(dub.INPUT_RATE, dtype=np.float32)

            mgr = dub.DubManager(root=root)
            with patch.object(config, "load_settings", return_value=settings), \
                 patch.object(dub, "probe_media", return_value={"duration": 1.0, "has_video": True, "has_audio": True}), \
                 patch.object(dub, "extract_audio", slow_extract):
                mgr.start(src, {})
                self.assertTrue(entered.wait(3.0))
                with self.assertRaises(RuntimeError):
                    mgr.start(src, {})  # un seul doublage a la fois
                self.assertTrue(mgr.cancel())
                release.set()
                state = None
                for _ in range(100):
                    state = mgr.status()["job"]["state"]
                    if state in ("cancelled", "error", "done"):
                        break
                    time.sleep(0.05)
            self.assertEqual(state, "cancelled")
            self.assertFalse(mgr.cancel())


class TestDubServerRoutes(unittest.TestCase):
    """Routes HTTP : upload brut, statut, media avec Range, page avec lecteur."""

    def setUp(self):
        from app import server
        self.server_mod = server
        self.mgr = server.dub.MANAGER
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "uploads").mkdir(parents=True, exist_ok=True)
        self.orig_root = self.mgr.root
        self.orig_start = self.mgr.start
        self.orig_status = self.mgr.status
        self.orig_file_for = self.mgr.file_for
        self.mgr.root = self.root
        self.started = []
        self.status_payload = {"ok": True, "job": None, "busy": False}

        def fake_start(src_path, options=None):
            self.started.append((Path(src_path), dict(options or {})))
            return {"job_id": "job_test", "state": "queued", "name": (options or {}).get("name")}

        self.mgr.start = fake_start
        self.mgr.status = lambda: dict(self.status_payload)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler())
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.mgr.root = self.orig_root
        self.mgr.start = self.orig_start
        self.mgr.status = self.orig_status
        self.mgr.file_for = self.orig_file_for
        self.tmp.cleanup()

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_upload_streams_file_and_starts_job(self):
        body = b"fake-video-bytes" * 100
        qs = urllib.parse.urlencode({"name": "Ma vidéo.mp4", "target_language": "es",
                                     "voice": "itsky", "engine": "local"})
        req = urllib.request.Request(self._url("/api/dub/upload?" + qs), data=body, method="POST",
                                     headers={"Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["job"]["job_id"], "job_test")
        self.assertEqual(len(self.started), 1)
        path, options = self.started[0]
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(path.parent, self.root / "uploads")
        self.assertFalse(list((self.root / "uploads").glob("*.part")))
        self.assertEqual(options, {"name": "Ma vidéo.mp4", "target_language": "es",
                                   "voice": "itsky", "engine": "local"})

    def test_upload_rejects_bad_ext_and_busy(self):
        req = urllib.request.Request(self._url("/api/dub/upload?name=malware.exe"), data=b"x", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 400)
        err = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertFalse(err["ok"])
        self.assertIn("Format", err["error"])
        self.assertEqual(self.started, [])
        self.status_payload = {"ok": True, "job": {"state": "running"}, "busy": True}
        req = urllib.request.Request(self._url("/api/dub/upload?name=ok.mp4"), data=b"x", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(self.started, [])

    def test_status_and_start_path(self):
        self.status_payload = {"ok": True, "job": {"job_id": "abc", "state": "done"}, "busy": False}
        with urllib.request.urlopen(self._url("/api/dub/status"), timeout=10) as r:
            self.assertEqual(json.loads(r.read().decode("utf-8"))["job"]["job_id"], "abc")
        video = self.root / "local film.mkv"
        video.write_bytes(b"mkv")
        req = urllib.request.Request(self._url("/api/dub/start"), method="POST",
                                     data=json.dumps({"path": str(video), "voice": "auto"}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(self.started[-1][0].name, "local film.mkv")
        self.assertEqual(self.started[-1][1], {"voice": "auto"})
        req = urllib.request.Request(self._url("/api/dub/start"), method="POST",
                                     data=json.dumps({"path": str(self.root / "absent.mp4")}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 404)

    def test_media_range_and_headers(self):
        media = self.root / "clip.mp4"
        payload = bytes(range(256)) * 4  # 1024 octets
        media.write_bytes(payload)
        vtt = self.root / "sub.vtt"
        vtt.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSalut\n", encoding="utf-8")
        files = {"original": media, "vtt_fr": vtt}
        self.mgr.file_for = lambda jid, kind: files.get(kind) if jid == "j1" else None
        url = self._url("/api/dub/media?job=j1&kind=original")
        # requete complete
        with urllib.request.urlopen(url, timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Accept-Ranges"], "bytes")
            self.assertEqual(int(r.headers["Content-Length"]), len(payload))
            self.assertEqual(r.read(), payload)
        # requete partielle (seek video)
        req = urllib.request.Request(url, headers={"Range": "bytes=100-199"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 100-199/1024")
            self.assertEqual(int(r.headers["Content-Length"]), 100)
            self.assertEqual(r.read(), payload[100:200])
        req = urllib.request.Request(url, headers={"Range": "bytes=1000-"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.read(), payload[1000:])
        req = urllib.request.Request(url, headers={"Range": "bytes=5000-"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 416)
        self.assertEqual(ctx.exception.headers["Content-Range"], "bytes */1024")
        # telechargement (Content-Disposition) + VTT + type inconnu/job inconnu
        with urllib.request.urlopen(url + "&download=1", timeout=10) as r:
            self.assertIn("attachment;", r.headers["Content-Disposition"])
        with urllib.request.urlopen(self._url("/api/dub/media?job=j1&kind=vtt_fr"), timeout=10) as r:
            self.assertTrue(r.headers["Content-Type"].startswith("text/vtt"))
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/api/dub/media?job=zzz&kind=original"), timeout=10)
        self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/api/dub/media?job=j1&kind=evil"), timeout=10)
        self.assertEqual(ctx.exception.code, 400)

    def test_index_contains_dub_card_and_player(self):
        with urllib.request.urlopen(self._url("/"), timeout=10) as r:
            html = r.read().decode("utf-8")
        for needle in ('id="dub-card"', 'id="dub-target-language"', 'id="dub-voice"',
                       'id="dub-engine"', 'id="dub-file"', 'id="btn-dub-start"',
                       'id="dub-video"', 'id="dub-sub-fr"', 'id="dub-sub-src"',
                       'id="dub-use-original"', 'id="btn-dub-pip"', 'id="btn-dub-fullscreen"',
                       'id="dub-rate"', 'id="dub-download"', 'id="dub-download-audio"',
                       'id="dub-url"', 'id="dub-show-transcript"', 'id="dub-lipsync"',
                       'id="theme-select"', 'id="density-select"'):
            self.assertIn(needle, html)
        self.assertIn("/style.css?v=14", html)
        self.assertIn("/app.js?v=17", html)
        with urllib.request.urlopen(self._url("/app.js"), timeout=10) as r:
            js = r.read().decode("utf-8")
        for needle in ("renderDubJob", "showDubPlayer", "startDub", "dubSyncTracks", "requestPictureInPicture"):
            self.assertIn(needle, js)


if __name__ == "__main__":
    unittest.main()
