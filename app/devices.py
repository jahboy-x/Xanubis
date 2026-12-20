"""Enumeration des peripheriques audio (WASAPI / soundcard)."""
from __future__ import annotations

from dataclasses import dataclass, asdict

import soundcard as sc


@dataclass
class DeviceInfo:
    id: str
    name: str
    kind: str  # "sortie" | "loopback" | "entree"

    def as_dict(self) -> dict:
        return asdict(self)


def list_speakers() -> list:
    try:
        return sc.all_speakers()
    except Exception:
        return []


def list_microphones(include_loopback: bool = True) -> list:
    try:
        return sc.all_microphones(include_loopback=include_loopback)
    except Exception:
        return []


def default_speaker():
    try:
        return sc.default_speaker()
    except Exception:
        return None


def default_speaker_id() -> str:
    spk = default_speaker()
    return str(spk.id) if spk is not None else ""


def list_outputs() -> list[DeviceInfo]:
    """Sorties de lecture (ou on peut envoyer la traduction)."""
    default_id = default_speaker_id()
    out = []
    for s in list_speakers():
        name = s.name + ("  (defaut)" if str(s.id) == default_id else "")
        out.append(DeviceInfo(id=str(s.id), name=name, kind="sortie"))
    return out


def list_sources() -> list[DeviceInfo]:
    """Sources d'ecoute : loopbacks (son du PC, Twitch, YouTube, jeux, visios) + micros.

    Le loopback porte le meme id que sa sortie : capturer le loopback avec id X
    revient a capturer ce qui est joue sur la sortie X.
    """
    out = []
    default_id = default_speaker_id()
    seen = set()
    for m in list_microphones(include_loopback=True):
        kind = "loopback" if getattr(m, "isloopback", False) else "entree"
        key = (str(m.id), kind)
        if key in seen:
            continue
        seen.add(key)
        if kind == "loopback":
            name = f"{m.name}  [son du PC]" + ("  (defaut)" if str(m.id) == default_id else "")
        else:
            name = f"{m.name}  [micro]"
        out.append(DeviceInfo(id=str(m.id), name=name, kind=kind))
    # loopbacks d'abord
    out.sort(key=lambda d: (d.kind != "loopback", d.name.lower()))
    return out


def devices_payload() -> dict:
    outputs = list_outputs()
    sources = list_sources()
    default_out = next((d.id for d in outputs if d.name.endswith("(defaut)")), outputs[0].id if outputs else "")
    default_src = next((d.id for d in sources if d.kind == "loopback" and d.name.endswith("(defaut)")),
                       next((d.id for d in sources if d.kind == "loopback"), sources[0].id if sources else ""))
    return {
        "outputs": [asdict(d) for d in outputs],
        "sources": [asdict(d) for d in sources],
        "default_output": default_out,
        "default_source": default_src,
        "default_speaker_id": default_speaker_id(),
    }
