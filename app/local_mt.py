"""Traduction locale gratuite Index-Translate-2B (llama.cpp, sans cle Internet).

Le serveur llama-server expose une API compatible OpenAI sur
http://127.0.0.1:18085/v1 ; app.translate l'utilise comme fournisseur
"index_translate". Aucun compte ni cle API n'est necessaire.
"""
from __future__ import annotations

import threading
import time
import urllib.request
from urllib.parse import urlparse

from .config import ROOT

INDEX_URL = "http://127.0.0.1:18085"
INDEX_MODEL_ALIAS = "Index-Translate-2B"


def model_path():
    return ROOT / "modeles" / "Index-Translate-2B.Q4_K_M.gguf"


def server_exe():
    return ROOT / "outils" / "llama" / "llama-server.exe"


_proc = None
_lock = threading.Lock()


def index_health(url: str = INDEX_URL, timeout: float = 1.0) -> bool:
    """True si le serveur de traduction locale repond (200 = pret)."""
    try:
        with urllib.request.urlopen((url or INDEX_URL).rstrip("/") + "/health", timeout=timeout) as r:
            return int(getattr(r, "status", 200)) == 200
    except Exception:
        return False


def ensure_index_server(url: str = INDEX_URL, log=None) -> None:
    """Demarre llama-server avec Index-Translate-2B s'il ne repond pas deja."""
    global _proc
    say = log or (lambda m: None)
    url = (url or INDEX_URL).rstrip("/")
    if index_health(url):
        say("Traduction locale Index-Translate 2B deja active (sans cle).")
        return
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return
        exe, model = server_exe(), model_path()
        if not exe.exists() or not model.exists():
            say("Index-Translate local introuvable : verifie outils/llama/llama-server.exe "
                "et modeles/Index-Translate-2B.Q4_K_M.gguf.")
            return
        try:
            port = urlparse(url).port or 18085
        except Exception:
            port = 18085
        cmd = [str(exe), "-m", str(model), "--alias", INDEX_MODEL_ALIAS,
               "--host", "127.0.0.1", "--port", str(port),
               "-ngl", "99", "-c", "2048", "-np", "1", "--jinja"]
        say("Demarrage de la traduction locale Index-Translate 2B (gratuit, sans cle)...")
        try:
            log_dir = ROOT / "enregistrements"
            log_dir.mkdir(exist_ok=True)
            log_file = open(log_dir / "index_translate.log", "ab", buffering=0)
            import subprocess
            _proc = subprocess.Popen(
                cmd, cwd=str(exe.parent), stdin=subprocess.DEVNULL,
                stdout=log_file, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as exc:
            say(f"Demarrage Index-Translate impossible : {exc}")
            return
    threading.Thread(target=_await_ready, args=(url, say), daemon=True).start()


def _await_ready(url: str, say) -> None:
    deadline = time.time() + 90
    while time.time() < deadline:
        if index_health(url, timeout=2.0):
            say("Traduction locale Index-Translate 2B prete : langage familier, sans cle.")
            return
        if _proc is not None and _proc.poll() is not None:
            say("Le serveur Index-Translate s'est arrete (voir enregistrements/index_translate.log).")
            return
        time.sleep(1.5)
    say("Index-Translate toujours en chargement (voir enregistrements/index_translate.log).")


def stop_index_server() -> None:
    """Arrete le serveur Index-Translate s'il a ete demarre par le portail."""
    global _proc
    proc, _proc = _proc, None
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
