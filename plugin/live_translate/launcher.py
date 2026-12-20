#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""XANUBIS — plugin STORM-LX.

Lance le portail Xanubis (traduction live + doublage vidéo multi-voix
clonées, 100 % local) et l'ouvre dans Firefox.

    python plugin/live_translate/launcher.py

Le noyau STORM-LX démarre ce script et lui parle en JSONL sur stdin :

    {"event": "menu_action", "action": "open"}   -> ouvrir le portail
    {"event": "shutdown"}                        -> s'arrêter (et le portail si lancé ici)
    {"event": "status"}                          -> état du portail et du doublage
    {"event": "tool_call", "id": ..., "name": "live_translate_status" | "live_translate_dub",
     "arguments": {...}}                         -> outil pour les agents

Tout ce qui est lisible est écrit sur stderr ; stdout ne porte que du JSON.
"""
import http.client
import io
import json
import os
import re
import shutil
import ssl
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
URL_FICHIER = HERE / "URL_ACCES.txt"
MARQUEUR = "URL A COLLER DANS CHROME"
PORT_DEFAUT = 8765

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
except Exception:
    pass

_emit_lock = threading.Lock()


def emit(payload):
    """Une ligne JSON stricte sur stdout (protocole du noyau)."""
    try:
        with _emit_lock:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except Exception:
        pass


def log(msg):
    try:
        sys.stderr.write("[xanubis] %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def _env(nom, defaut=""):
    return (os.environ.get("QTL_" + nom) or defaut)


def trouver_app():
    """Dossier de l'application Xanubis (voisin du dossier plugin, ou racine du depot)."""
    candidats = []
    if _env("HOME"):
        candidats.append(Path(_env("HOME")))
    candidats += [
        HERE / "QwenTwitchLive",
        HERE.parent / "QwenTwitchLive",
        HERE.parent.parent / "QwenTwitchLive",
        HERE.parent.parent.parent / "QwenTwitchLive",
        HERE / "Xanubis",
        HERE.parent / "Xanubis",
        HERE.parent.parent / "Xanubis",
        HERE.parent.parent,          # depot Xanubis : plugin/live_translate/ -> racine du depot
        HERE.parent,                 # launcher.py pose a cote de main.py
    ]
    for c in candidats:
        try:
            if (c / "main.py").is_file():
                return c.resolve()
        except Exception:
            continue
    return None


def lire_port(app):
    try:
        cfg = json.loads((app / "config.json").read_text(encoding="utf-8"))
        p = int(cfg.get("portal_port") or PORT_DEFAUT)
        if 1 <= p <= 65535:
            return p
    except Exception:
        pass
    return PORT_DEFAUT


def python_app(app):
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python", "venv/Scripts/python.exe"):
        p = app / rel
        if p.is_file():
            return str(p)
    return sys.executable


def portail_debout(url):
    """Le portail Xanubis répond-il sur cette adresse ?"""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/dub/status", timeout=2) as r:
            return b'"ok"' in r.read(400)
    except Exception:
        return False


def ecrire_url(url, lan_url="", pub_url=""):
    """URL_ACCES.txt : marqueur, puis une ligne http par adresse
    (ordinateur, telephone Wi-Fi, telephone carte mobile / Internet)."""
    lignes = [MARQUEUR, url]
    if lan_url:
        lignes.append(lan_url)
    if pub_url:
        lignes.append(pub_url)
    try:
        URL_FICHIER.write_text("\n".join(lignes) + "\n", encoding="utf-8")
    except Exception:
        pass


def lan_ip():
    """Adresse IPv4 de cet ordinateur sur le reseau local (vide si aucune)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return ""


def afficher_urls(url, lan_url="", pub_url=""):
    """Laisse les adresses visibles dans le terminal pour les ouvrir dans un autre navigateur."""
    log("--------------------------------------------------------------")
    log("URL ordinateur : %s" % url)
    if lan_url:
        log("URL telephone en Wi-Fi (Chrome) : %s" % lan_url)
    if pub_url:
        log("URL telephone en carte mobile / 4G-5G (Chrome, partout) : %s" % pub_url)
    log("Copie une URL pour l'ouvrir dans un autre navigateur.")
    log("--------------------------------------------------------------")


def ouvrir_navigateur(url):
    """Ouvre le portail dans Firefox (repli : navigateur par défaut)."""
    url = str(url or "").strip()
    if not url or _env("NO_BROWSER") == "1":
        return False
    candidats = []
    if _env("FIREFOX"):
        candidats.append(_env("FIREFOX"))
    ff = shutil.which("firefox") or shutil.which("firefox.exe")
    if ff:
        candidats.insert(0, ff)
    candidats += [
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    ]
    for exe in candidats:
        if exe and os.path.isfile(exe):
            try:
                subprocess.Popen([exe, url], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return True
            except Exception:
                continue
    try:
        if os.name == "nt":
            os.startfile(url)          # noqa: S606 — demande explicite
        else:
            webbrowser.open(url)
        return True
    except Exception:
        return False


def demarrer_portail(app, url):
    """Démarre le portail s'il ne tourne pas déjà. Rend le processus créé, sinon None."""
    if portail_debout(url):
        log("portail déjà lancé : %s" % url)
        return None
    logf = HERE / "portail.log"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    f = None
    try:
        f = open(logf, "ab")
    except Exception:
        f = None
    try:
        proc = subprocess.Popen(
            [python_app(app), "main.py", "--no-browser"],
            cwd=str(app), stdin=subprocess.DEVNULL,
            stdout=f if f is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT, env=env, creationflags=flags)
    except Exception as exc:
        log("démarrage du portail impossible : %s" % exc)
        if f is not None:
            try:
                f.close()
            except Exception:
                pass
        return None
    fin = time.time() + 60.0
    while time.time() < fin:
        if portail_debout(url):
            log("portail prêt : %s (pid %s)" % (url, proc.pid))
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
            return proc
        if proc.poll() is not None:
            break
        time.sleep(0.3)
    log("le portail n'a pas répondu dans les 60 s (voir %s)" % logf)
    if f is not None:
        try:
            f.close()
        except Exception:
            pass
    return proc if proc.poll() is None else None


def arreter_portail(proc, nom="portail"):
    """Arrête un processus lancé par ce plugin (portail ou tunnel)."""
    if proc is None or proc.poll() is not None:
        return
    log("arrêt du %s (pid %s)" % (nom, proc.pid))
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10)
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ------------------------------------------------------------------ acces Internet (telephone en 4G/5G)
CLOUDFLARED_URL = ("https://github.com/cloudflare/cloudflared/releases/latest/download/"
                   "cloudflared-windows-amd64.exe")
TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def trouver_cloudflared():
    """cloudflared : dans le dossier du plugin, sinon dans le PATH."""
    for c in (HERE / "cloudflared.exe", HERE / "cloudflared"):
        if c.is_file():
            return str(c)
    return shutil.which("cloudflared") or shutil.which("cloudflared.exe") or ""


def installer_cloudflared():
    """Télécharge cloudflared.exe dans le dossier du plugin (une seule fois)."""
    if os.name != "nt":
        return ""
    cible = HERE / "cloudflared.exe"
    tmp = HERE / "cloudflared.exe.part"
    log("cloudflared absent : téléchargement (une seule fois, ~35 Mo)...")
    try:
        req = urllib.request.Request(CLOUDFLARED_URL,
                                     headers={"User-Agent": "xanubis"})
        with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, length=1024 * 256)
        if tmp.stat().st_size < 5_000_000:
            raise RuntimeError("fichier téléchargé trop petit")
        os.replace(str(tmp), str(cible))
        log("cloudflared installé : %s" % cible)
        return str(cible)
    except Exception as exc:
        log("téléchargement de cloudflared impossible : %s" % exc)
        try:
            tmp.unlink()
        except Exception:
            pass
        return ""


def _sonde_publique(pub_url):
    """Le portail repond-il sur l'adresse publique ?

    Le DNS de Windows garde parfois en cache un « nom inconnu » juste apres
    la creation du tunnel : on demande l'IP a Cloudflare (DNS over HTTPS) et
    on se connecte directement, avec le bon nom TLS.
    """
    hote = pub_url.split("//", 1)[-1].split("/", 1)[0]
    try:
        req = urllib.request.Request(
            "https://cloudflare-dns.com/dns-query?name=%s&type=A" % hote,
            headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        ip = ""
        for ans in data.get("Answer") or []:
            if ans.get("type") == 1 and ans.get("data"):
                ip = str(ans["data"])
                break
        if not ip:
            return False
        ctx = ssl.create_default_context()
        brut = socket.create_connection((ip, 443), timeout=8)
        sock = ctx.wrap_socket(brut, server_hostname=hote)
        conn = http.client.HTTPSConnection(hote, timeout=8, context=ctx)
        conn.sock = sock
        try:
            conn.request("GET", "/api/dub/status",
                         headers={"Host": hote, "Accept": "application/json"})
            rep = conn.getresponse()
            corps = rep.read(200)
            return rep.status == 200 and b'"ok"' in corps
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        return False


def demarrer_tunnel(base):
    """Ouvre le portail sur Internet (URL https trycloudflare) pour le téléphone
    en carte mobile (4G/5G). Rend (processus, url_publique) ou (None, '')."""
    if _env("TUNNEL") == "0":
        return None, ""
    exe = trouver_cloudflared() or installer_cloudflared()
    if not exe:
        log("accès Internet (carte mobile) indisponible : cloudflared introuvable.")
        return None, ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [exe, "tunnel", "--url", base, "--no-autoupdate"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=flags)
    except Exception as exc:
        log("démarrage du tunnel impossible : %s" % exc)
        return None, ""
    trouve = threading.Event()
    url_pub = [""]

    def _lire_sortie():
        try:
            for brut in proc.stdout:
                ligne = brut.decode("utf-8", "replace").strip()
                if not ligne:
                    continue
                if not url_pub[0]:
                    m = TUNNEL_URL_RE.search(ligne)
                    if m:
                        url_pub[0] = m.group(0)
                        trouve.set()
        except Exception:
            pass

    threading.Thread(target=_lire_sortie, name="cloudflared-sortie", daemon=True).start()
    trouve.wait(30.0)
    if not url_pub[0] or proc.poll() is not None:
        log("le tunnel Internet n'a pas démarré (pas de réponse de Cloudflare).")
        arreter_portail(proc, "tunnel")
        return None, ""
    pub = url_pub[0].rstrip("/") + "/"
    fin = time.time() + 20.0
    while time.time() < fin:
        if _sonde_publique(pub) or portail_debout(pub):
            log("accès Internet prêt : %s" % pub)
            return proc, pub
        time.sleep(1.0)
    log("tunnel lancé, mais l'adresse publique ne répond pas encore : %s" % pub)
    return proc, pub


# ------------------------------------------------------------------ outils agents
def _http_json(url, payload=None, timeout=30.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def outil_statut(base):
    try:
        st = _http_json(base + "/api/dub/status", timeout=8.0)
    except Exception as exc:
        return {"ok": False, "error": "portail injoignable : %s" % exc}
    job = st.get("job") or {}
    if not job:
        return {"ok": True, "busy": bool(st.get("busy")), "job": None,
                "message": "Aucun doublage pour le moment."}
    return {
        "ok": True, "busy": bool(st.get("busy")),
        "job": {
            "id": job.get("id") or job.get("job_id"),
            "name": job.get("name"),
            "state": job.get("state"),
            "stage": job.get("stage_label"),
            "progress": job.get("progress"),
            "engine": job.get("engine_label") or job.get("engine"),
            "target_language": job.get("target_language"),
            "source_language": job.get("source_language"),
            "segments": len(job.get("segments") or []),
            "speakers": len(job.get("speakers") or []),
            "error": job.get("error") or "",
        },
    }


def outil_doubler(base, args):
    args = args if isinstance(args, dict) else {}
    chemin = str(args.get("path") or args.get("chemin") or "").strip()
    url = str(args.get("url") or "").strip()
    if not chemin and not url:
        return {"ok": False, "error": "Indique 'path' (fichier local) ou 'url' (vidéo à télécharger)."}
    payload = {}
    for k in ("target_language", "voice", "engine"):
        if args.get(k):
            payload[k] = str(args[k])
    try:
        if url:
            payload["url"] = url
            r = _http_json(base + "/api/dub/url", payload, timeout=1800.0)
        else:
            payload["path"] = chemin
            r = _http_json(base + "/api/dub/start", payload, timeout=30.0)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")).get("error")
        except Exception:
            detail = str(exc)
        return {"ok": False, "error": detail or str(exc)}
    except Exception as exc:
        return {"ok": False, "error": "doublage impossible : %s" % exc}
    job = r.get("job") or {}
    return {
        "ok": bool(r.get("ok", True)),
        "job_id": job.get("job_id") or job.get("id"),
        "name": job.get("name"),
        "state": job.get("state"),
        "message": "Doublage lancé : « %s » (%s)." % (job.get("name") or "?", job.get("state") or "?"),
    }


# ------------------------------------------------------------------ noyau STORM-LX
def ecouter_noyau(base, arreter, etat=None):
    """Écoute les messages JSONL du noyau (stdin). La fin de stdin n'arrête rien."""
    etat = etat if etat is not None else {}
    for ligne in sys.stdin:
        ligne = (ligne or "").strip()
        if not ligne:
            continue
        try:
            msg = json.loads(ligne)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        evt = str(msg.get("event") or "")
        if evt == "menu_action":
            afficher_urls(base + "/", etat.get("lan_url") or "",
                          etat.get("pub_url") or "")
            log("ouverture du portail dans Firefox : %s" % base)
            ouvrir_navigateur(base + "/")
        elif evt == "tool_call":
            nom = str(msg.get("name") or "")
            args = msg.get("arguments") or {}
            if nom == "live_translate_status":
                res = outil_statut(base)
            elif nom == "live_translate_dub":
                res = outil_doubler(base, args)
            else:
                res = {"ok": False, "error": "outil inconnu : %s" % nom}
            emit({"event": "tool_result", "id": msg.get("id"), "name": nom, "result": res})
        elif evt == "status":
            emit({"event": "status", "portail": base + "/", "dub": outil_statut(base)})
        elif evt == "shutdown":
            log("le noyau demande l'arrêt")
            arreter.set()
            return


def main():
    app = trouver_app()
    if app is None:
        log("application Xanubis introuvable (dossier voisin du dossier plugin).")
        return 1
    port = lire_port(app)
    base = "http://127.0.0.1:%d" % port
    proc = demarrer_portail(app, base)
    if not portail_debout(base):
        for p in range(port, port + 10):
            if portail_debout("http://127.0.0.1:%d" % p):
                base = "http://127.0.0.1:%d" % p
                break
    if not portail_debout(base):
        log("portail injoignable (voir portail.log).")
        arreter_portail(proc)
        return 1
    lan_url = ""
    ip_lan = lan_ip()
    if ip_lan:
        essai_lan = "http://%s:%d/" % (ip_lan, int(base.rsplit(":", 1)[1]))
        if portail_debout(essai_lan):
            lan_url = essai_lan
    url = base + "/"
    ecrire_url(url, lan_url)                 # dispo tout de suite pour le noyau
    tunnel_proc, pub_url = demarrer_tunnel(base)
    if pub_url:
        ecrire_url(url, lan_url, pub_url)
    emit({"event": "ready", "plugin": "live_translate", "url": url,
          "lan_url": lan_url, "public_url": pub_url, "gere": proc is not None})
    afficher_urls(url, lan_url, pub_url)
    log("Xanubis prêt%s" % ("" if proc is not None else " (portail déjà lancé)"))
    arreter = threading.Event()
    etat = {"lan_url": lan_url, "pub_url": pub_url}
    try:
        threading.Thread(target=ecouter_noyau, args=(base, arreter, etat),
                         name="live-translate-noyau", daemon=True).start()
    except Exception:
        pass
    if not os.environ.get("STOORM_PLUGIN_ID"):
        ouvrir_navigateur(base + "/")
    try:
        while not arreter.wait(1.0):
            pass
    except KeyboardInterrupt:
        log("arrêt")
    finally:
        if tunnel_proc is not None:
            arreter_portail(tunnel_proc, "tunnel Internet")
        arreter_portail(proc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
