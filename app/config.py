"""Chargement / sauvegarde de la configuration (.env + config.json)."""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
CONFIG_PATH = ROOT / "config.json"

DEFAULTS = {
    # langue de l'interface graphique (fr, en, ...)
    "ui_language": "fr",
    # "local" (gratuit, sans cle), "qwen", "fish" ou "elevenlabs"
    "provider": "local",
    # --- Local (gratuit, aucune cle) ---
    "local_asr_engine": "whisper",
    "local_asr_model": "phonon-2",
    "local_whisper_model": "large-v3",
    "local_tts_engine": "auto",
    "local_reference_wav": "",
    "local_reference_ref_text": "",
    "local_qwen_url": "http://127.0.0.1:18084",
    # modele Qwen3-TTS local : auto (1.7B sur GPU, 0.6B sur CPU), base_17 ou base_06
    "local_qwen_model": "auto",
    # ressemblance de la voix : auto (clone complet en doublage, timbre seul en direct),
    # full (clone complet partout) ou speaker_only (timbre seul partout)
    "local_qwen_similarity": "auto",
    "local_qwen_voice": "streamer",
    "local_qwen_autostart": True,
    "local_device": "auto",
    # filtrage : ne traduire que la voix du streamer (ignore musique et dialogues du jeu)
    "local_voice_filter": True,
    "local_voice_filter_threshold": 0.4,
    # memoire des voix clonees : nom du streamer -> voix clonee (persistee)
    "voice_memory": {},
    # cloner automatiquement la voix quand le nom du streamer n'est pas en memoire
    "auto_clone_streamer": True,
    # dernier streamer utilise (pre-remplit le champ au prochain lancement)
    "last_streamer": "",
    # --- Doublage de videos (multi-voix en arriere-plan + lecteur integre) ---
    # moteur : auto (Qwen / Alibaba LiveTranslate si cle, sinon Qwen3-TTS local), local, qwen_live
    "dub_engine": "auto",
    # langue cible du doublage (fr, en, es, de...)
    "dub_target_language": "fr",
    # voix : auto = cloner chaque voix de la video ; sinon nom d'une voix clonee
    "dub_voice": "auto",
    # synchronisation labiale de la video doublee (MuseTalk)
    "dub_lipsync": False,
    # modele Whisper du doublage : auto = large-v3 s'il est en cache, sinon small
    "dub_asr_model": "auto",
    "translate_backend": "auto",
    # modele choisi pour le fournisseur API ("" = choix automatique rapide)
    "translate_model": "",
    # cles API saisies dans Xanubis : fournisseur -> cle (jamais affichee)
    "translate_api_keys": {},
    # --- Fish Audio (ASR temps reel -> traduction locale -> TTS voix clonee) ---
    "fish_voice_id": "",
    "fish_model": "s3-pro",
    "fish_asr_model": "transcribe-stream-2",
    "fish_latency": "balanced",
    "fish_endpoint_override": "",
    # --- Qwen / Alibaba ---
    "region": "singapore",
    "workspace_id": "",
    "endpoint_override": "",
    "model": "qwen3.8-livetranslate-flash-realtime",
    "voice_clone": True,
    "voice_clone_frequency": "once",
    "hotwords": {},
    # --- ElevenLabs ---
    "elevenlabs_voice_id": "",
    "elevenlabs_model": "eleven_v4_turbo",
    "elevenlabs_endpoint_override": "",
    # --- commun ---
    "target_language": "fr",
    "source_language": "",
    "save_translation": True,
    "allow_same_device": False,
    "demo": False,
    "source_device": "",
    "output_device": "",
    "portal_port": 8765,
    # 0.0.0.0 = joignable depuis le telephone / un autre appareil du meme Wi-Fi.
    # Mettre 127.0.0.1 pour limiter a cet ordinateur.
    "portal_host": "0.0.0.0",
}

SECRET_KEYS = {"DASHSCOPE_API_KEY", "ELEVENLABS_API_KEY", "FISH_API_KEY"}


def read_env(path: Path = ENV_PATH) -> dict:
    data = {}
    if not path.exists():
        return data
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        data[key.strip()] = value
    return data


def write_env(values: dict, path: Path = ENV_PATH) -> None:
    """Ecrit des cles sans toucher aux lignes de commentaire existantes."""
    existing = []
    if path.exists():
        existing = path.read_text(encoding="utf-8").splitlines()
    keys = set(values)
    out = []
    for line in existing:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.strip().startswith("#") else None
        if k in keys:
            out.append(f"{k}={values[k]}")
            keys.discard(k)
        else:
            out.append(line)
    for k in keys:
        out.append(f"{k}={values[k]}")
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")


def load_settings() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    env = read_env()
    cfg["api_key"] = os.environ.get("DASHSCOPE_API_KEY") or env.get("DASHSCOPE_API_KEY", "")
    cfg["elevenlabs_api_key"] = os.environ.get("ELEVENLABS_API_KEY") or env.get("ELEVENLABS_API_KEY", "")
    cfg["fish_api_key"] = os.environ.get("FISH_API_KEY") or env.get("FISH_API_KEY", "")
    cfg.setdefault("hotwords", {})
    if os.environ.get("QWEN_DEMO") == "1":
        cfg["demo"] = True
    return cfg


def save_settings(patch: dict) -> dict:
    cfg = load_settings()
    known = {k: v for k, v in patch.items() if k in DEFAULTS}
    cfg.update(known)
    prov = str(patch.get("translate_api_key_provider") or "").strip().lower()
    val = str(patch.get("translate_api_key_value") or "").strip()
    if prov and val:
        keys = dict(cfg.get("translate_api_keys") or {})
        keys[prov] = val
        cfg["translate_api_keys"] = keys
    to_store = {k: cfg[k] for k in DEFAULTS}
    CONFIG_PATH.write_text(json.dumps(to_store, indent=2, ensure_ascii=False), encoding="utf-8")
    if patch.get("api_key"):
        write_env({"DASHSCOPE_API_KEY": str(patch["api_key"]).strip()})
    if patch.get("elevenlabs_api_key"):
        write_env({"ELEVENLABS_API_KEY": str(patch["elevenlabs_api_key"]).strip()})
    if patch.get("fish_api_key"):
        write_env({"FISH_API_KEY": str(patch["fish_api_key"]).strip()})
    return load_settings()


def _mask(secret: str) -> str:
    if len(secret) > 12:
        return secret[:6] + "..." + secret[-4:]
    return "*" * len(secret)


def public_settings() -> dict:
    """Sans les secrets (on ne renvoie que leur presence)."""
    cfg = load_settings()
    out = {k: cfg[k] for k in DEFAULTS}
    key = cfg.get("api_key") or ""
    out["has_api_key"] = bool(key)
    out["api_key_mask"] = _mask(key)
    el = cfg.get("elevenlabs_api_key") or ""
    out["has_elevenlabs_key"] = bool(el)
    out["elevenlabs_key_mask"] = _mask(el)
    fk = cfg.get("fish_api_key") or ""
    out["has_fish_key"] = bool(fk)
    out["fish_key_mask"] = _mask(fk)
    try:
        from .local import qwen_health
        out["qwen_server_ready"] = qwen_health(cfg.get("local_qwen_url") or "", timeout=0.8)
    except Exception:
        out["qwen_server_ready"] = False
    out["translate_backends"] = _available_translate_backends()
    out["translate_api_keys"] = sorted(
        k for k, v in (cfg.get("translate_api_keys") or {}).items() if v)
    try:
        from . import translate
        out["translate_providers"] = translate.api_providers()
    except Exception:
        out["translate_providers"] = []
    return out


def _available_translate_backends() -> list:
    try:
        from . import translate
        return translate.available_backends()
    except Exception:
        return []
