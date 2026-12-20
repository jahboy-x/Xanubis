"""Traduction texte -> francais.

Moteurs :
  - argos : 100% hors ligne (recommande pour la latence)
  - deeptranslator : en ligne, gratuit, sans cle
  - fournisseurs API du catalogue commun (fournisseurs_ia.py, celui de Trixie) :
    Google Gemini, Mistral, NVIDIA, Groq, OpenRouter, DeepSeek, Cerebras...
    Les cles sont lues dans les fichiers de Trixie / CoudeGueule et les
    variables d'environnement. Une cle saisie dans Xanubis (config.json
    -> translate_api_keys) est prioritaire.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import ROOT, load_settings

ARGOS = "argos"
DEEPT = "deeptranslator"
INDEX = "index_translate"
INDEX_SERVER = "http://127.0.0.1:18085"
_LOCAL_PROVIDERS = {INDEX}

# Noms de langues en anglais pour le prompt Index-Translate
_INDEX_LANG_NAMES = {
    "fr": "French", "en": "English", "es": "Spanish", "de": "German",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish",
    "ru": "Russian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese",
    "ar": "Arabic", "tr": "Turkish", "hi": "Hindi", "sv": "Swedish",
    "da": "Danish", "nb": "Norwegian", "fi": "Finnish", "cs": "Czech",
    "el": "Greek", "he": "Hebrew", "ro": "Romanian", "id": "Indonesian",
}

_ALIASES = {
    "english": "en", "french": "fr", "spanish": "es", "german": "de",
    "italian": "it", "portuguese": "pt", "dutch": "nl", "polish": "pl",
    "russian": "ru", "japanese": "ja", "korean": "ko", "chinese": "zh",
    "mandarin": "zh", "cantonese": "zh", "turkish": "tr", "arabic": "ar",
    "hindi": "hi", "swedish": "sv", "danish": "da", "norwegian": "nb",
    "finnish": "fi", "czech": "cs", "greek": "el", "hebrew": "he",
}

_LANG_NAMES = {
    "fr": "français", "en": "anglais", "es": "espagnol", "de": "allemand",
    "it": "italien", "pt": "portugais", "nl": "néerlandais", "pl": "polonais",
    "ru": "russe", "ja": "japonais", "ko": "coréen", "zh": "chinois",
    "ar": "arabe", "tr": "turc", "hi": "hindi", "sv": "suédois",
    "da": "danois", "nb": "norvégien", "fi": "finnois", "cs": "tchèque",
    "el": "grec", "he": "hébreu", "ro": "roumain", "id": "indonésien",
    "ln": "lingala",
}

_install_lock = threading.Lock()
_argos_ready: set = set()
_torch_patched = False


def _patch_torch_weights_only() -> None:
    """Correctif pour Argos + torch >= 2.6 (checkpoints locaux de confiance)."""
    global _torch_patched
    if _torch_patched:
        return
    try:
        import torch

        orig = torch.load
        if getattr(orig, "_qtl_weights_only_patch", False):
            _torch_patched = True
            return

        def _load(*args, **kwargs):
            kwargs["weights_only"] = False
            return orig(*args, **kwargs)

        _load._qtl_weights_only_patch = True  # type: ignore[attr-defined]
        torch.load = _load
        _torch_patched = True
    except Exception:
        pass


def normalize_lang(lang: str) -> str:
    """Ramene un code de langue (nom long, locale BCP-47...) a l'ISO 639-1."""
    if not lang:
        return ""
    lang = str(lang).strip().lower().replace("_", "-")
    short = lang.split("-")[0]
    if lang in _ALIASES:
        return _ALIASES[lang]
    return _ALIASES.get(short, short)


# ── Catalogue des fournisseurs (fournisseurs_ia.py de Trixie) ─────────────

_LOCAUX = ("ollama", "lmstudio", "vllm", "llamacpp", "local_server")

# Fournisseurs presents dans le catalogue Trixie mais absents de fournisseurs_ia.py
_EXTRA = {
    "mistral": {"label": "Mistral (API)", "base": "https://api.mistral.ai/v1",
                "cle": "MISTRAL_API_KEY", "modele": "mistral-small-latest",
                "gratuit": "🆓 palier gratuit", "famille": "openai"},
    "openrouter": {"label": "OpenRouter (API)", "base": "https://openrouter.ai/api/v1",
                   "cle": "OPENROUTER_API_KEY", "modele": "openai/gpt-4o-mini",
                   "gratuit": "🆓 modèles :free gratuits", "famille": "openai"},
    INDEX: {"label": "Index-Translate 2B (local)", "base": INDEX_SERVER + "/v1",
            "cle": "", "modele": "Index-Translate-2B",
            "gratuit": "🆓 local, sans clé", "famille": "openai"},
}

_catalogue_cache: dict | None = None


def _load_catalogue() -> dict:
    """{id: {label, base, cle, modele, famille}} — catalogue Trixie complet."""
    global _catalogue_cache
    if _catalogue_cache is not None:
        return _catalogue_cache
    cat: dict = {}
    try:
        parent = str(Path(ROOT).resolve().parent)
        import sys
        if parent not in sys.path:
            sys.path.insert(0, parent)
        import fournisseurs_ia as fia
        for pid in fia.ids(avec_locaux=True):
            f = fia.infos(pid) or {}
            cat[pid] = {
                "label": f.get("label") or pid,
                "base": f.get("base") or "",
                "cle": f.get("cle") or "",
                "modele": f.get("modele") or "",
                "gratuit": f.get("gratuit") or "",
                "famille": f.get("famille") or "openai",
            }
    except Exception:
        cat = {}
    for pid, f in _EXTRA.items():
        cat.setdefault(pid, dict(f))
    _catalogue_cache = cat
    return cat


def _api_catalogue() -> dict:
    return {pid: f for pid, f in _load_catalogue().items()
            if pid not in _LOCAUX and f.get("base")}


def _secrets_files() -> list[Path]:
    parent = Path(ROOT).resolve().parent
    return [
        parent / "webzi_workspace" / ".secrets" / "api_config.json",
        parent / "webzi_workspace" / ".secrets" / "api_keys.json",
        parent / "plugin" / "coudegueule" / "coudegueule" / "coudegueule.json",
    ]


_key_cache: dict = {"t": 0.0, "data": {}}


def _file_keys() -> dict:
    """{provider: key} lu dans les fichiers Trixie / CoudeGueule (cache 10 s)."""
    now = time.monotonic()
    if now - _key_cache["t"] < 10.0:
        return _key_cache["data"]
    out: dict = {}
    for p in _secrets_files():
        try:
            if not p.is_file():
                continue
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        # api_config.json : {provider: {key|api_key, ...}}
        for k, v in d.items():
            if isinstance(v, dict) and ("key" in v or "api_key" in v):
                val = str(v.get("key") or v.get("api_key") or "").strip()
                if val:
                    out.setdefault(str(k).lower(), val)
        # coudegueule.json : {"api_keys": {provider: key}}
        ak = d.get("api_keys")
        if isinstance(ak, dict):
            for k, v in ak.items():
                val = str(v or "").strip()
                if val:
                    out.setdefault(str(k).lower(), val)
        # api_keys.json : {provider: key} (hors fournisseurs TTS)
        if p.name == "api_keys.json":
            for k, v in d.items():
                if isinstance(v, str) and v.strip():
                    out.setdefault(str(k).lower(), v.strip())
    _key_cache["t"] = now
    _key_cache["data"] = out
    return out


_ENV_ALIASES = {"google": ("GEMINI_API_KEY", "GOOGLE_API_KEY")}


def api_key(pid: str, cfg: dict | None = None) -> str:
    """Cle API d'un fournisseur : saisie QTL, puis variable d'env, puis fichiers."""
    pid = str(pid or "").strip().lower()
    if pid in _LOCAL_PROVIDERS:
        return "local"          # serveur local : aucune cle necessaire
    cat = _api_catalogue()
    f = cat.get(pid) or {}
    cfg = cfg if cfg is not None else load_settings()
    typed = (cfg.get("translate_api_keys") or {}).get(pid)
    if str(typed or "").strip():
        return str(typed).strip()
    noms = []
    if f.get("cle"):
        noms.append(str(f["cle"]))
    noms += list(_ENV_ALIASES.get(pid, ()))
    for n in noms:
        v = str(os.environ.get(n) or "").strip()
        if v:
            return v
    return str(_file_keys().get(pid) or "")


def list_models_for(pid: str) -> list[str]:
    """Modeles proposes par un fournisseur (necessite une cle)."""
    pid = str(pid or "").strip().lower()
    f = _api_catalogue().get(pid)
    if not f:
        raise RuntimeError(f"fournisseur inconnu : {pid}")
    key = api_key(pid)
    if not key:
        raise RuntimeError(f"aucune cle API pour {f.get('label') or pid}")
    return _list_models(pid, f, key)


# Fournisseurs volontairement exclus : l'utilisateur n'a pas de cle chez eux.
# Seul Groq est utilise pour la traduction (Argos reste le secours hors ligne).
_DISABLED_PROVIDERS = {"nvidia", "google", "google_aistudio", "mistral", "openrouter"}


def api_providers() -> list[dict]:
    """Tous les fournisseurs API du catalogue, avec presence de cle."""
    cfg = load_settings()
    out = []
    for pid, f in _api_catalogue().items():
        out.append({"id": pid, "label": f.get("label") or pid,
                    "gratuit": str(f.get("gratuit") or ""),
                    "local": pid in _LOCAL_PROVIDERS,
                    "has_key": bool(api_key(pid, cfg)) and pid not in _DISABLED_PROVIDERS})
    return out


def _api_ids() -> list[str]:
    return list(_api_catalogue().keys())


def available_backends() -> list:
    out = []
    try:
        import argostranslate  # noqa: F401
        out.append(ARGOS)
    except Exception:
        pass
    try:
        import deep_translator  # noqa: F401
        out.append(DEEPT)
    except Exception:
        pass
    for p in api_providers():
        if p["has_key"]:
            out.append(p["id"])
    return out


def pick_backend(preferred: str = "auto") -> str:
    pref = (preferred or "auto").strip().lower()
    have = available_backends()
    if pref in have:
        return pref
    if ARGOS in have:
        return ARGOS
    if DEEPT in have:
        return DEEPT
    for p in have:
        return p
    return ""


# ── Argos / deep-translator ───────────────────────────────────────────────

def _install_argos_package(src: str, tgt: str) -> None:
    _patch_torch_weights_only()
    from argostranslate import package, translate

    langs = {l.code: l for l in translate.get_installed_languages()}
    if src in langs and tgt in langs:
        try:
            langs[src].get_translation(langs[tgt])
            return
        except Exception:
            pass
    package.update_package_index()
    match = next((p for p in package.get_available_packages()
                  if p.from_code == src and p.to_code == tgt), None)
    if match is None:
        raise RuntimeError(f"Aucun paquet Argos hors ligne {src}->{tgt}.")
    package.install_from_path(match.download())


def _translate_argos(text: str, src: str, tgt: str) -> str:
    _patch_torch_weights_only()
    from argostranslate import translate

    key = (src, tgt)
    if key not in _argos_ready:
        with _install_lock:
            if key not in _argos_ready:
                _install_argos_package(src, tgt)
                _argos_ready.add(key)
    return translate.translate(text, src, tgt) or ""


def _translate_deep(text: str, src: str, tgt: str) -> str:
    from deep_translator import GoogleTranslator

    return GoogleTranslator(source=src or "auto", target=tgt).translate(text) or ""


# ── Fournisseurs API (chat completions) ───────────────────────────────────

_models_cache: dict = {}
_failed_models: set = set()
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Xanubis"


def _url_models(base: str) -> str:
    b = base.rstrip("/")
    if b.endswith("/chat/completions"):
        b = b[: -len("/chat/completions")]
    return b + "/models"


def _url_chat(pid: str, f: dict) -> str:
    base = f["base"].rstrip("/")
    if str(f.get("famille") or "") == "anthropic":
        return base + "/messages"
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


_BAD_MODEL_WORDS = ("embed", "whisper", "tts", "image", "dall", "audio",
                    "moderation", "rerank", "guard", "ocr", "vision", "-vl",
                    "realtime", "transcribe", "speech", "code", "coder",
                    "search", "safety", "classifier", "reward", "gliner", "pii",
                    "detector", "decision", "decider", "clip", "cosmos",
                    "calibration", "video", "riva", "omni", "reasoning")
_FAST_WORDS = ("bolt", "lightning", "flash-lite", "flash", "instant",
               "mini", "small", "nano", "8b", "7b", "haiku", "lite",
               "turbo", "fast", "chat")


def _list_models(pid: str, f: dict, key: str) -> list:
    """Modeles de texte proposes par le fournisseur (les plus rapides d'abord)."""
    headers = {"User-Agent": _UA}
    if str(f.get("famille") or "") == "anthropic":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    else:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(_url_models(f["base"]), headers=headers)
    with urllib.request.urlopen(req, timeout=6.0) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    out = []
    for m in (d.get("data") or d.get("models") or []):
        mid = str(m.get("id") or m.get("name") or "")
        if mid.startswith("models/"):
            mid = mid[len("models/"):]
        low = mid.lower()
        if not mid or any(x in low for x in _BAD_MODEL_WORDS):
            continue
        out.append(mid)
    # les modeles rapides / petits (mieux pour le direct) passent devant
    def _rank(m):
        low = m.lower()
        for i, w in enumerate(_FAST_WORDS):
            if w in low:
                return i
        return len(_FAST_WORDS)
    out.sort(key=_rank)
    return out


_models_list_cache: dict = {}


def _provider_models(pid: str, f: dict, key: str) -> list:
    """Liste des modeles texte d'un fournisseur (cache memoire)."""
    if pid in _models_list_cache:
        return _models_list_cache[pid]
    try:
        ms = _list_models(pid, f, key)
    except Exception:
        ms = []
    if ms:
        _models_list_cache[pid] = ms
    return ms


def _pick_model(pid: str, f: dict, key: str, skip: str = "") -> str:
    if pid in _models_cache and not skip:
        return _models_cache[pid]
    try:
        candidates = _list_models(pid, f, key)
    except Exception as exc:
        if skip:
            raise RuntimeError(f"liste des modeles {pid} impossible : {exc}")
        # pas de listage : on garde le modele du catalogue (s'il n'est pas deja en echec)
        if f.get("modele") and pid not in _failed_models:
            return str(f["modele"])
        raise RuntimeError(f"liste des modeles {pid} impossible : {exc}")
    if skip:
        candidates = [m for m in candidates if m != skip]
    if not candidates:
        raise RuntimeError(f"aucun modele de texte chez {pid}")
    model = candidates[0]
    _models_cache[pid] = model
    return model


def _clean(text: str) -> str:
    t = str(text or "").strip()
    t = re.sub(r"<think>.*?</think>", "", t, flags=re.I | re.S).strip()
    t = re.sub(r"^```(?:[a-z]+)?\s*|\s*```$", "", t, flags=re.I | re.S).strip()
    t = re.sub(r"^(?:traduction|translation)\s*:\s*", "", t, flags=re.I).strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'«»":
        t = t[1:-1].strip()
    return t


def _call_api(pid: str, f: dict, key: str, model: str, text: str,
              system: str, tgt: str):
    url = _url_chat(pid, f)
    headers = {"User-Agent": _UA, "Content-Type": "application/json"}
    if str(f.get("famille") or "") == "anthropic":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        body = {"model": model, "max_tokens": 400, "system": system,
                "messages": [{"role": "user", "content": text}]}
    else:
        headers["Authorization"] = "Bearer " + key
        if pid in ("google", "google_aistudio"):
            sep = "&" if "?" in url else "?"
            url = url + sep + "key=" + urllib.request.quote(key, safe="")
        body = {"model": model, "temperature": 0.0, "max_tokens": 400,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": text}]}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=12.0) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _index_prompt(text: str, src: str, tgt: str) -> str:
    """Prompt Index-Translate : traduction fidele avec style parle naturel et familier."""
    lang = _INDEX_LANG_NAMES.get(tgt, tgt)
    return (f"Please translate the following text into {lang} and strictly follow all constraints.\n\n"
            f"[Source]\n{text}\n\n"
            "[Constraints]\n"
            "1. [Note] Social Media (Viral / Gen-Z) casual spoken tone: translate slang and idioms "
            "by their real meaning in everyday spoken language, never word-for-word.\n\n"
            "Output only the translation without any explanation.")


# Fragment de consigne que le petit modele laisse parfois echapper en fin de reponse.
_INDEX_LEAK_RE = re.compile(
    r"\n\s*(?:\[(?:Contraintes|Constraints|Note)\]|\d+\.\s*\[Note\])"
    r"|^\s*\[(?:Contraintes|Constraints|Note)\]"
    r"|Output only the translation", re.I | re.M)


def _index_clean(text: str) -> str:
    """Nettoie la reponse Index-Translate (retire un eventuel gabarit recopie)."""
    t = _clean(text)
    m = _INDEX_LEAK_RE.search(t)
    if m:
        t = t[:m.start()].strip()
    return t


def _translate_index_local(text: str, src: str, tgt: str, f: dict, cfg: dict) -> str:
    """Traduction via le serveur local Index-Translate-2B (llama.cpp, sans cle)."""
    chosen = str(cfg.get("translate_model") or "").strip()
    model = str(f.get("modele") or "Index-Translate-2B")
    if chosen and chosen != INDEX:
        cand = chosen[len(INDEX) + 1:] if chosen.startswith(INDEX + "/") else chosen
        if cand:
            model = cand
    url = _url_chat(INDEX, f)
    headers = {"User-Agent": _UA, "Content-Type": "application/json",
               "Authorization": "Bearer local"}

    def _ask(prompt: str) -> str:
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0, "max_tokens": 400,
                "chat_template_kwargs": {"enable_thinking": False}}
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20.0) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as exc:
            raise RuntimeError(f"Index-Translate local injoignable sur {INDEX_SERVER} "
                               f"(lance-le ou verifie enregistrements/index_translate.log) : {exc}") from exc
        try:
            raw = d["choices"][0]["message"]["content"]
            if isinstance(raw, list):
                raw = "".join(str(x.get("text") or "") for x in raw if isinstance(x, dict))
        except Exception:
            raise RuntimeError("reponse Index-Translate illisible")
        return str(raw or "")

    lang = _INDEX_LANG_NAMES.get(tgt, tgt)
    raw = _ask(_index_prompt(text, src, tgt))
    leaked = bool(_INDEX_LEAK_RE.search(raw))
    out = _index_clean(raw)
    # gabarit recopie, sortie vide ou anormalement longue : on retente avec le prompt simple
    if leaked or not out or len(out) > max(120, len(text) * 5):
        plain = (f"Translate the following text into {lang}. "
                 "Output the translation directly, without any explanation:\n\n" + text)
        out2 = _index_clean(_ask(plain))
        if out2 and not _INDEX_LEAK_RE.search(out2) and len(out2) <= max(160, len(text) * 5):
            out = out2
    if not out:
        raise RuntimeError("traduction vide renvoyee par Index-Translate")
    return out


def _translate_api(text: str, src: str, tgt: str, pid: str, cfg: dict | None = None) -> str:
    cat = _api_catalogue()
    f = cat.get(pid)
    if not f:
        raise RuntimeError(f"fournisseur inconnu : {pid}")
    cfg = cfg if cfg is not None else load_settings()
    key = api_key(pid, cfg)
    if pid == INDEX:
        return _translate_index_local(text, src, tgt, f, cfg)
    if not key:
        raise RuntimeError(f"aucune cle API pour {f.get('label') or pid} "
                           "(saisis-la dans Reglages, ou variable "
                           f"{f.get('cle') or 'API_KEY'})")
    lang_name = _LANG_NAMES.get(tgt, tgt)
    src_name = _LANG_NAMES.get(src, src or "la langue d'origine")
    system = ("Tu es traducteur pour un direct ou une vidéo. Traduis le texte en "
              f"{lang_name} (depuis {src_name}). Utilise un ton parl\u00e9 naturel et familier, "
              "comme un jeune locuteur natif : rends l'argot, les expressions, l'humour et le "
              "vrai langage de tous les jours par des \u00e9quivalents vivants, jamais un style "
              "scolaire ni du mot \u00e0 mot. Reste court et garde le sens. R\u00e9ponds uniquement "
              "par la traduction, sans guillemets ni commentaire.")
    chosen = str(cfg.get("translate_model") or "").strip()
    # Modele force : soit "groq/openai/gpt-oss-120b" (prefixe fournisseur),
    # soit l'identifiant choisi dans l'interface ("openai/gpt-oss-120b"),
    # accepte seulement s'il existe bien chez ce fournisseur.
    model = ""
    if chosen and chosen != pid:
        cand = chosen[len(pid) + 1:] if chosen.startswith(pid + "/") else chosen
        listed = _provider_models(pid, f, key)
        if cand and (not listed or cand in listed):
            model = cand
    model = model or _pick_model(pid, f, key)
    try:
        d = _call_api(pid, f, key, model, text, system, tgt)
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:
            pass
        # le modele force peut etre invalide : on tente le premier modele
        # disponible chez le fournisseur (quel que soit le code d'erreur)
        try:
            model2 = _pick_model(pid, f, key, skip=model)
            d = _call_api(pid, f, key, model2, text, system, tgt)
        except urllib.error.HTTPError as exc2:
            try:
                detail2 = exc2.read().decode("utf-8", "replace")[:160]
            except Exception:
                detail2 = ""
            raise RuntimeError(f"{pid} HTTP {exc2.code} {detail2}")
        except Exception as exc2:
            raise RuntimeError(f"{pid} : {exc2}")
    except Exception:
        # le modele force peut echouer (timeout, 429, etc.) : on tente
        # le premier modele du provider avant d'abandonner
        try:
            model2 = _pick_model(pid, f, key, skip=model)
            d = _call_api(pid, f, key, model2, text, system, tgt)
        except Exception as exc2:
            raise RuntimeError(f"{pid} : {exc2}")
    if str(f.get("famille") or "") == "anthropic":
        parts = d.get("content") or []
        out = "".join(str(p.get("text") or "") for p in parts
                      if isinstance(p, dict))
    else:
        try:
            out = d["choices"][0]["message"]["content"]
            if isinstance(out, list):
                out = "".join(str(x.get("text") or "") for x in out
                              if isinstance(x, dict))
        except Exception:
            raise RuntimeError(f"reponse {pid} illisible")
    out = _clean(out)
    if not out:
        raise RuntimeError(f"traduction vide renvoyee par {pid}")
    return out


def translate_text(text: str, source: str = "", target: str = "fr",
                   backend: str = "auto") -> str:
    """Traduit `text` vers `target` (defaut : francais). Leve si echec."""
    text = (text or "").strip()
    if not text:
        return ""
    tgt = normalize_lang(target) or "fr"
    src = normalize_lang(source)
    pref = (backend or "auto").strip().lower()
    if pref in _DISABLED_PROVIDERS:
        pref = "auto"

    # Choix explicite d'un fournisseur API : on l'utilise tel quel. En cas d'echec,
    # seul Argos (hors ligne, sans cle) peut prendre le relais ; jamais un autre
    # fournisseur API (l'utilisateur n'a pas de cle chez les autres).
    if pref in _api_catalogue():
        try:
            return _translate_api(text, src, tgt, pref)
        except Exception as exc:
            last_exc = exc
            if ARGOS in available_backends():
                try:
                    return _translate_argos(text, src or "en", tgt)
                except Exception as exc2:
                    last_exc = exc2
            raise RuntimeError(f"{pref} : {last_exc}") from last_exc

    if pref == "deeptranslator":
        return _translate_deep(text, src, tgt)

    order = []
    have = available_backends()
    if pref in have:
        order.append(pref)
    # en "auto" : les API avec cle d'abord (meilleure qualite pour le
    # langage courant), puis Argos comme repli hors ligne.
    if pref == "auto":
        for p in sorted(api_providers(), key=lambda x: x["id"]):
            if p["has_key"] and p["id"] not in order:
                order.append(p["id"])
    for b in (ARGOS, DEEPT):
        if b in have and b not in order:
            order.append(b)

    if not order:
        raise RuntimeError(
            "Aucun moteur de traduction disponible. Installe argostranslate "
            "(hors ligne) ou choisis un fournisseur API avec une cle.")

    last_exc: Exception | None = None
    for b in order:
        try:
            if b == ARGOS and src:
                return _translate_argos(text, src, tgt)
            if b == DEEPT:
                return _translate_deep(text, src, tgt)
            if b in _api_catalogue():
                return _translate_api(text, src, tgt, b)
        except Exception as exc:
            last_exc = exc
            continue
    if ARGOS in have:
        try:
            return _translate_argos(text, src or "en", tgt)
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"Traduction impossible : {last_exc}")
