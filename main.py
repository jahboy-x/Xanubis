"""Xanubis - traduction live et doublage video (Twitch, YouTube, jeux, visios).

    python main.py              ouvre http://127.0.0.1:8765
    python main.py --demo       mode demo (bips, aucun appel API)
    python main.py --no-browser
"""
from __future__ import annotations

import ctypes
import os
import sys

_SINGLE_INSTANCE_MUTEX = None


def _acquire_single_instance_lock() -> bool:
    """Empeche deux instances du portail de tourner en meme temps (Windows).

    Renvoie True si le verrou a ete obtenu, False sinon (une autre instance tourne).
    """
    global _SINGLE_INSTANCE_MUTEX
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        return True
    mutex = kernel32.CreateMutexW(None, False, "Xanubis_SingleInstance_v1")
    if not mutex:
        return True  # impossible de creer le mutex : on laisse passer
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        try:
            kernel32.CloseHandle(mutex)
        except Exception:
            pass
        return False
    _SINGLE_INSTANCE_MUTEX = mutex  # garder la reference vivante
    return True


def main() -> int:
    if not _acquire_single_instance_lock():
        print("Une instance de Xanubis est deja en cours.")
        print("Ferme-la (fenetre noire ou processus python) avant d'en relancer une autre.")
        return 1
    if "--demo" in sys.argv:
        os.environ["QWEN_DEMO"] = "1"
    from app import server

    server.run(open_browser="--no-browser" not in sys.argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
