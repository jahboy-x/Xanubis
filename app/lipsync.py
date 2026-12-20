"""Synchronisation labiale (lip-sync) optionnelle apres le doublage.

Moteur : MuseTalk 1.5 (licence MIT, temps reel sur GPU, bon compromis
qualite/vitesse). Il est installe dans vendor/MuseTalk avec ses poids.

Utilisation dans le pipeline de doublage :
  - apres mux_video() : la video doublee et la piste VF sont donnees a
    MuseTalk, qui redessine la bouche pour coller a l'audio francais.
  - si MuseTalk est absent ou echoue, on renvoie None : le doublage reste
    valable, simplement sans lip-sync.

Le module ne fait aucun telechargement : les poids sont deja locaux.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional

from .config import ROOT

MUSETALK_DIR = ROOT / "vendor" / "MuseTalk"
WEIGHTS_DIR = MUSETALK_DIR / "models"


def available() -> bool:
    """True si MuseTalk et ses poids principaux sont installes."""
    needed = [
        MUSETALK_DIR / "scripts" / "inference.py",
        WEIGHTS_DIR / "musetalkV15" / "unet.pth",
        WEIGHTS_DIR / "musetalkV15" / "musetalk.json",
        WEIGHTS_DIR / "sd-vae" / "diffusion_pytorch_model.bin",
        WEIGHTS_DIR / "whisper" / "pytorch_model.bin",
        WEIGHTS_DIR / "dwpose" / "dw-ll_ucoco_384.pth",
        WEIGHTS_DIR / "face-parse-bisent" / "79999_iter.pth",
        WEIGHTS_DIR / "face-parse-bisent" / "resnet18-5c106cde.pth",
    ]
    return all(p.exists() for p in needed)


def _ffmpeg_exe() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg introuvable : installe-le pour le lip-sync.")
    return exe


def run(video: Path, audio: Path, out_video: Path, log: Optional[Callable[[str], None]] = None,
        cancel: Optional[Callable[[], bool]] = None) -> Optional[Path]:
    """Applique MuseTalk sur `video` avec la piste `audio` (VF).

    Renvoie le chemin de la video synchronisee, ou None si MuseTalk est absent
    ou a echoue. `cancel()` permet d'abandonner proprement.
    """
    say = log or (lambda m: None)
    if not available():
        say("Lip-sync : MuseTalk n'est pas installe (vendor/MuseTalk et ses poids) : etape ignoree.")
        return None
    video = Path(video)
    audio = Path(audio)
    out_video = Path(out_video)
    if not video.is_file() or not audio.is_file():
        say("Lip-sync : video ou audio introuvable : etape ignoree.")
        return None
    work = out_video.parent / "lipsync_work"
    work.mkdir(parents=True, exist_ok=True)
    cfg = work / "task.yaml"
    result_dir = work / "result"
    # les chemins doivent etre relatifs au dossier MuseTalk (config YAML)
    def rel(p: Path) -> str:
        try:
            return Path(os.path.relpath(p.resolve(), MUSETALK_DIR.resolve())).as_posix()
        except Exception:
            return p.resolve().as_posix()
    cfg.write_text(
        "task_0:\n"
        f" video_path: \"{rel(video)}\"\n"
        f" audio_path: \"{rel(audio)}\"\n"
        " bbox_shift: 0\n",
        encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    exe = str(ROOT / ".venv" / "Scripts" / "python.exe")
    if not Path(exe).is_file():
        exe = os.sys.executable
    cmd = [exe, "-m", "scripts.inference",
           "--inference_config", str(cfg),
           "--unet_model_path", "models/musetalkV15/unet.pth",
           "--unet_config", "models/musetalkV15/musetalk.json",
           "--version", "v15", "--result_dir", str(result_dir)]
    say("Lip-sync (MuseTalk) : synchronisation de la bouche avec la VF…")
    try:
        proc = subprocess.run(cmd, cwd=str(MUSETALK_DIR), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=7200)
    except Exception as exc:
        say(f"Lip-sync impossible ({exc}) : video doublee conservee sans sync labiale.")
        return None
    if cancel and cancel():
        say("Lip-sync annule.")
        return None
    tail = (proc.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
    if proc.returncode != 0:
        say("Lip-sync echoue : " + (" | ".join(tail) or "MuseTalk a renvoye une erreur"))
        return None
    # MuseTalk ecrit une video dans result_dir (nom variable) : on prend la plus recente
    candidates = sorted(result_dir.rglob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        say("Lip-sync : MuseTalk n'a produit aucune video.")
        return None
    src = candidates[0]
    try:
        ff = _ffmpeg_exe()
        # remet l'audio VF (MuseTalk peut reencoder le son) et copie la video
        subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(src), "-i", str(audio),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                        "-shortest", str(out_video)],
                       check=True, timeout=3600)
    except Exception as exc:
        say(f"Lip-sync : remontage impossible ({exc}) : video MuseTalk conservee.")
        shutil.copyfile(src, out_video)
    shutil.rmtree(work, ignore_errors=True)
    say("Lip-sync termine : la bouche suit la VF.")
    return out_video
