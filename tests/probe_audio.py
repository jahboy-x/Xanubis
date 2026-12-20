"""Diagnostic audio : liste les peripheriques et teste la capture loopback."""
import threading
import time
import wave

import numpy as np
import soundcard as sc


def main() -> int:
    speaker = sc.default_speaker()
    default_name = speaker.name if speaker is not None else None
    print("=== Sorties (speakers) ===")
    for m in sc.all_speakers():
        print(f"  - {m.name!r}  default={m.name == default_name}  id={m.id!r}")
    print()
    print("=== Entrees (micros + loopback) ===")
    for m in sc.all_microphones(include_loopback=True):
        print(f"  - {m.name!r}  loopback={'loopback' in str(m.id).lower()}")

    if speaker is None:
        print("\nAucun peripherique de sortie.")
        return 1
    print(f"\nSortie par defaut : {speaker.name!r}")

    loop = sc.default_microphone() if "loopback" in str(sc.default_microphone().id).lower() else None
    if loop is None:
        loop = sc.get_microphone(id=str(speaker.id), include_loopback=True)
    if loop is None:
        print("Loopback introuvable pour cette sortie.")
        return 1
    print(f"Loopback           : {loop.name!r}")

    sr = 16000
    captured = []

    def record():
        with loop.recorder(samplerate=sr, channels=1, blocksize=1600) as rec:
            t0 = time.time()
            while time.time() - t0 < 3.0:
                captured.append(rec.record(numframes=1600).copy())

    th = threading.Thread(target=record)
    th.start()
    time.sleep(0.4)
    # bruit de test sur la sortie par defaut
    tone = (0.3 * np.sin(2 * np.pi * 440 * np.arange(int(sr * 1.6)) / sr)).astype(np.float32)
    speaker.play(tone, samplerate=sr)
    th.join()

    audio = np.concatenate(captured, axis=0).reshape(-1)
    rms = float(np.sqrt(np.mean(audio**2))) if audio.size else 0.0
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    print(f"\nEchantillons captures : {audio.size} ({audio.size / sr:.2f} s)")
    print(f"RMS={rms:.5f}  Peak={peak:.5f}")
    print("=> LOOPBACK OK" if peak > 0.01 else "=> SILENCE : verifie que la sortie par defaut est bien celle utilisee par Chrome")

    with wave.open(str(__file__).replace("probe_audio.py", "loopback_capture.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
