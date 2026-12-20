const $ = (id) => document.getElementById(id);

// --- Internationalisation de l'interface ---
// Dictionnaire {français -> traduction} charge depuis /api/i18n?lang=xx.
// Repli : anglais, puis français (texte original).
const I18N_CACHE = {};
let I18N_EN = null;
async function loadI18n(lang) {
  lang = (lang || "fr").toLowerCase().split("-")[0];
  if (I18N_CACHE[lang]) return I18N_CACHE[lang];
  if (lang === "fr") { I18N_CACHE[lang] = {}; return {}; }
  try {
    const r = await fetch(`/api/i18n?lang=${encodeURIComponent(lang)}`);
    const d = r.ok ? await r.json() : {};
    I18N_CACHE[lang] = d || {};
  } catch (e) { I18N_CACHE[lang] = {}; }
  return I18N_CACHE[lang];
}
async function ensureEnglish() {
  if (I18N_EN) return I18N_EN;
  I18N_EN = await loadI18n("en");
  return I18N_EN;
}
function translateTextNode(node, dict, enDict, lang) {
  const orig = node.nodeValue;
  const trimmed = orig.trim();
  if (!trimmed) return;
  let tr = (dict && Object.prototype.hasOwnProperty.call(dict, trimmed)) ? dict[trimmed] : null;
  if (!tr || tr === trimmed) {
    // repli anglais si la traduction est absente ou identique a la source
    if (enDict && lang !== "en") {
      const enTr = enDict[trimmed];
      if (enTr && enTr !== trimmed) tr = enTr;
    }
  }
  if (tr && tr !== trimmed) {
    // conserver l'indentation initiale/finale
    const leading = orig.match(/^\s*/)[0];
    const trailing = orig.match(/\s*$/)[0];
    node.nodeValue = leading + tr + trailing;
  }
}
let CURRENT_LANG = "fr";
async function applyUiLanguage(lang) {
  lang = (lang || "fr").toLowerCase().split("-")[0];
  CURRENT_LANG = lang;
  document.documentElement.lang = lang;
  // capturer les textes originaux (français) une seule fois
  if (!window.__I18N_ORIGINALS__) {
    window.__I18N_ORIGINALS__ = new Map();
    const w0 = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null);
    while (w0.nextNode()) window.__I18N_ORIGINALS__.set(w0.currentNode, w0.currentNode.nodeValue);
  }
  const originals = window.__I18N_ORIGINALS__;
  const dict = await loadI18n(lang);
  const enDict = (lang !== "en") ? await ensureEnglish() : dict;
  // restaurer les originaux puis traduire
  for (const [n, v] of originals) { try { n.nodeValue = v; } catch (e) {} }
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const n of nodes) translateTextNode(n, dict, enDict, lang);
  // titre
  try {
    const t = document.title;
    // on ne traduit le titre que s'il est dans le dictionnaire
    if (dict && dict[t]) document.title = dict[t];
    else if (enDict && enDict[t]) document.title = enDict[t];
  } catch (e) {}
  try { localStorage.setItem("qtl_ui_language", lang); } catch (e) {}
}
// helper global pour re-traduire apres un rendu dynamique
function retranslate() { applyUiLanguage(CURRENT_LANG).catch(() => {}); }

let settings = {};
let src = null;          // EventSource SSE
let playerActive = false;
let audioEl = null;

async function api(path, opts) {
  const res = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts));
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

/* ======================= Thèmes et apparences ======================= */
const APP_THEMES = ["nuit", "minuit", "clair", "sable", "neon", "ocean", "foret", "sakura", "contraste"];
const APP_DENSITIES = ["normal", "compact", "large"];

function applyTheme(theme) {
  const t = APP_THEMES.indexOf(theme) >= 0 ? theme : "nuit";
  document.documentElement.setAttribute("data-theme", t);
  if ($("theme-select")) $("theme-select").value = t;
  try { localStorage.setItem("qtl_theme", t); } catch (e) { /* ignore */ }
}

function applyDensity(density) {
  const d = APP_DENSITIES.indexOf(density) >= 0 ? density : "normal";
  document.documentElement.setAttribute("data-density", d);
  if ($("density-select")) $("density-select").value = d;
  try { localStorage.setItem("qtl_density", d); } catch (e) { /* ignore */ }
}

function initAppearance() {
  let t = "nuit", d = "normal";
  try {
    t = localStorage.getItem("qtl_theme") || "nuit";
    d = localStorage.getItem("qtl_density") || "normal";
  } catch (e) { /* stockage indisponible */ }
  applyTheme(t);
  applyDensity(d);
  if ($("theme-select")) $("theme-select").onchange = (e) => applyTheme(e.target.value);
  if ($("density-select")) $("density-select").onchange = (e) => applyDensity(e.target.value);
}

function log(msg) {
  const el = $("log");
  const t = new Date().toLocaleTimeString("fr-FR");
  el.textContent += `[${t}] ${msg}\n`;
  el.scrollTop = el.scrollHeight;
}

function setState(state, detail) {
  const el = $("state");
  el.className = "state " + state;
  const labels = { idle: "Arrêté", connecting: "Connexion…", running: "En traduction", stopping: "Arrêt…" };
  el.textContent = (labels[state] || state) + (detail ? " — " + detail : "");
  $("btn-start").disabled = state !== "idle";
  $("btn-stop").disabled = state === "idle" || state === "stopping";
}

function setCaption(data) {
  if (data.fr !== undefined && data.fr !== "") $("caption-fr").textContent = data.fr;
  if (data.src !== undefined) $("caption-src").textContent = data.src || "…";
}

async function loadDevices(preferredSource) {
  const d = await api("/api/devices");
  const out = $("output");
  out.innerHTML = "";
  const none = new Option("— aucune (écoute dans le navigateur) —", "");
  out.add(none);
  for (const o of d.outputs) out.add(new Option(o.name, o.id));
  out.value = settings.output_device || d.default_speaker_id || "";
  if (![...out.options].some((o) => o.value === out.value)) out.value = "";

  const s = $("source");
  s.innerHTML = "";
  for (const x of d.sources) s.add(new Option(x.name, x.id));
  const wanted = preferredSource || settings.source_device || d.default_source;
  s.value = [...s.options].some((o) => o.value === wanted) ? wanted : d.default_source;
}

function fillTranslateBackends() {
  const sel = $("translate_backend");
  if (!sel) return;
  const providers = settings.translate_providers || [];
  sel.innerHTML = "";
  sel.appendChild(new Option("auto — hors ligne si possible, sinon une API", "auto"));
  sel.appendChild(new Option("Argos — hors ligne (gratuit)", "argos"));
  for (const p of providers) {
    const tag = p.local ? " ✓ local, sans clé" : (p.has_key ? " ✓ clé détectée" : " (clé requise)");
    const free = p.gratuit ? ` — ${p.gratuit}` : " — payant";
    sel.appendChild(new Option(`${p.label}${free}${tag}`, p.id));
  }
  sel.value = settings.translate_backend || "auto";
  if (![...sel.options].some((o) => o.value === sel.value)) sel.value = "auto";
  updateTranslateHint();
}

const translateModelsCache = {};

async function loadTranslateModels(pid, force) {
  const sel = $("translate_model");
  if (!sel) return;
  sel.innerHTML = "";
  sel.appendChild(new Option("auto (modèle rapide du fournisseur)", ""));
  const prov = (settings.translate_providers || []).find((p) => p.id === pid);
  if (!prov) { sel.disabled = true; return; }
  sel.disabled = false;
  let models = translateModelsCache[pid];
  if (!models || force) {
    try {
      const r = await api(`/api/translate/models?provider=${encodeURIComponent(pid)}`);
      models = r.ok ? (r.models || []) : [];
      translateModelsCache[pid] = models;
      if (!r.ok && r.error) log(`Modèles ${prov.label} : ${r.error}`);
    } catch (e) {
      models = [];
      log("Modèles indisponibles : " + e.message);
    }
  }
  // un modele deja enregistre doit rester visible meme si absent de la liste
  const saved = settings.translate_model || "";
  if (saved && models.indexOf(saved) < 0) models = [saved].concat(models);
  for (const m of models) sel.appendChild(new Option(m, m));
  sel.value = saved;
  if (![...sel.options].some((o) => o.value === sel.value)) sel.value = "";
}

function updateTranslateHint() {
  const sel = $("translate_backend");
  const hint = $("translate-key-hint");
  const key = $("translate_api_key");
  if (!sel || !hint || !key) return;
  const pid = sel.value;
  const prov = (settings.translate_providers || []).find((p) => p.id === pid);
  if (prov) {
    const mine = (settings.translate_api_keys || []).includes(pid);
    hint.textContent = prov.local
      ? `${prov.label} traduit en local, sans clé Internet.`
      : prov.has_key
        ? `Clé API prête pour ${prov.label}${mine ? " (saisie dans ce logiciel)" : " (détectée dans Trixie/CoudeGueule)"}.`
        : `${prov.label} n'a pas de clé détectée : colle ta clé ci-dessus puis Enregistrer.`;
    key.disabled = !!prov.local;
  } else {
    hint.textContent = pid === "argos"
      ? "Argos traduit hors ligne, sans clé."
      : "auto utilise Argos hors ligne, puis un fournisseur API avec clé.";
    key.disabled = true;
  }
  loadTranslateModels(pid);
}

function toggleProvider() {
  const p = $("provider").value;
  $("block-local").classList.toggle("hidden", p !== "local");
  $("block-fish").classList.toggle("hidden", p !== "fish");
  $("block-elevenlabs").classList.toggle("hidden", p !== "elevenlabs");
  $("block-qwen").classList.toggle("hidden", p !== "qwen");
}

async function openPage(page) {
  try {
    const r = await api("/api/open_page", { method: "POST", body: JSON.stringify({ page }) });
    log("Page ouverte : " + r.url);
  } catch (e) {
    log("Erreur : " + e.message);
  }
}

async function loadSettings() {
  settings = await api("/api/settings");
  $("provider").value = settings.provider || "local";
  toggleProvider();

  $("local_asr_engine").value = settings.local_asr_engine || "auto";
  $("local_asr_model").value = settings.local_asr_model || "phonon-2";
  $("local_whisper_model").value = settings.local_whisper_model || "large-v3";
  $("local_tts_engine").value = settings.local_tts_engine || "auto";
  if ($("auto_clone_streamer")) $("auto_clone_streamer").checked = settings.auto_clone_streamer !== false;
  $("local_reference_wav").value = settings.local_reference_wav || "";
  $("local_qwen_url").value = settings.local_qwen_url || "http://127.0.0.1:18084";
  if ($("local_qwen_model")) $("local_qwen_model").value = settings.local_qwen_model || "auto";
  if ($("local_qwen_similarity")) $("local_qwen_similarity").value = settings.local_qwen_similarity || "auto";
  if ($("dub-lipsync")) $("dub-lipsync").checked = !!settings.dub_lipsync;
  if ($("dub-lipsync-dub")) $("dub-lipsync-dub").checked = !!settings.dub_lipsync;
  $("local_qwen_voice").value = settings.local_qwen_voice || "streamer";
  $("local_qwen_autostart").checked = settings.local_qwen_autostart !== false;
  const qs = $("qwen-status");
  if (qs) qs.textContent = settings.qwen_server_ready
    ? "Serveur Qwen3-TTS : actif — le clonage de la voix du streamer est disponible."
    : "Serveur Qwen3-TTS : inactif — la voix de sortie sera celle de Windows.";
  $("local_device").value = settings.local_device || "auto";
  fillTranslateBackends();

  $("fish_api_key").placeholder = settings.has_fish_key
    ? `clé enregistrée (${settings.fish_key_mask})` : "laisser vide pour garder la clé actuelle";
  $("fish-key-status").textContent = settings.has_fish_key
    ? "Clé API Fish Audio enregistrée en local (.env). Elle n'est jamais affichée."
    : "Aucune clé API Fish Audio enregistrée pour l'instant.";
  $("fish_voice_id").value = settings.fish_voice_id || "";
  $("fish_model").value = settings.fish_model || "s3-pro";
  $("fish_latency").value = settings.fish_latency || "balanced";
  $("fish_endpoint_override").value = settings.fish_endpoint_override || "";

  $("elevenlabs_api_key").placeholder = settings.has_elevenlabs_key
    ? `clé enregistrée (${settings.elevenlabs_key_mask})` : "xi-... (laisser vide pour garder)";
  $("elevenlabs-key-status").textContent = settings.has_elevenlabs_key
    ? "Clé API ElevenLabs enregistrée en local (.env). Elle n'est jamais affichée."
    : "Aucune clé API ElevenLabs enregistrée pour l'instant.";
  $("elevenlabs_voice_id").value = settings.elevenlabs_voice_id || "";
  $("elevenlabs_model").value = settings.elevenlabs_model || "eleven_v4_turbo";
  $("elevenlabs_endpoint_override").value = settings.elevenlabs_endpoint_override || "";

  $("api_key").placeholder = settings.has_api_key ? `clé enregistrée (${settings.api_key_mask})` : "sk-...";
  $("key-status").textContent = settings.has_api_key
    ? "Clé API enregistrée en local (.env). Elle n'est jamais affichée."
    : "Aucune clé API enregistrée pour l'instant.";
  $("workspace_id").value = settings.workspace_id || "";
  $("endpoint_override").value = settings.endpoint_override || "";
  $("region").value = settings.region || "singapore";
  $("target_language").value = settings.target_language || "fr";
  if ($("ui-language")) $("ui-language").value = settings.ui_language || "fr";
  applyUiLanguage(settings.ui_language || "fr");
  $("voice_clone").checked = settings.voice_clone !== false;
  $("voice_clone_frequency").value = settings.voice_clone_frequency || "once";
  $("save_translation").checked = settings.save_translation !== false;
  $("allow_same_device").checked = !!settings.allow_same_device;
  if ($("local_voice_filter")) $("local_voice_filter").checked = settings.local_voice_filter !== false;
  if ($("local_voice_filter_threshold")) $("local_voice_filter_threshold").value = settings.local_voice_filter_threshold || 0.40;
  $("demo").checked = !!settings.demo;
  $("hotwords").value = Object.entries(settings.hotwords || {}).map(([k, v]) => `${k} = ${v}`).join("\n");
  const p = $("provider").value;
  const missing = p === "local" ? false
    : p === "fish" ? !settings.has_fish_key
    : p === "elevenlabs" ? !settings.has_elevenlabs_key
    : (!settings.has_api_key || !settings.workspace_id);
  if (missing) $("settings").open = true;
  if (p === "fish" && !(settings.translate_backends || []).length) {
    log("Aucun moteur de traduction locale installé : pip install argostranslate (hors ligne) ou pip install deep-translator.");
  }
  if (settings.demo) log("Mode démo actif : bips de test, aucun appel API.");
  if ($("dub-target-language")) {
    const langs = [...$("dub-target-language").options].map((o) => o.value);
    const tl = settings.dub_target_language || "fr";
    if (langs.indexOf(tl) < 0) $("dub-target-language").appendChild(new Option(tl, tl));
    $("dub-target-language").value = tl;
  }
  if ($("dub-engine")) {
    const eng = settings.dub_engine || "auto";
    $("dub-engine").value = ["auto", "local", "qwen_live"].indexOf(eng) >= 0 ? eng : "auto";
  }
  updateDubEngineBadge();
  loadDubVoices();
  fillStreamerList();
  loadVoices();
  retranslate();
}

function parseHotwords(text) {
  const out = {};
  for (const line of text.split("\n")) {
    const m = line.split("=");
    if (m.length >= 2) {
      const k = m[0].trim();
      const v = m.slice(1).join("=").trim();
      if (k && v) out[k] = v;
    }
  }
  return out;
}

/* --- mémoire des voix : liste des streamers déjà clonés --- */
function fillStreamerList() {
  const dl = $("streamer-list");
  if (!dl) return;
  const mem = settings.voice_memory || {};
  const names = Object.values(mem).map((e) => e && e.streamer).filter(Boolean).sort();
  dl.innerHTML = "";
  for (const n of names) dl.appendChild(new Option(n, n));
  const hint = $("streamer-hint");
  if (hint) hint.textContent = names.length
    ? `Voix en mémoire : ${names.join(", ")}`
    : "Aucune voix en mémoire : la première fois, 8 s du son seront captées pour cloner la voix.";
}

async function loadVoices() {
  const box = $("voice-list");
  if (!box) return;
  try {
    const r = await api("/api/voices");
    const voices = r.voices || [];
    box.innerHTML = "";
    for (const v of voices) {
      const row = document.createElement("div");
      row.className = "voice-row";
      const info = document.createElement("div");
      const name = document.createElement("span");
      name.className = "voice-name";
      name.textContent = v.streamer || "(sans nom)";
      info.appendChild(name);
      const meta = document.createElement("span");
      meta.className = "voice-meta";
      const parts = [`voix : ${v.voice}`];
      parts.push(v.in_qwen ? "prête" : "absente du serveur");
      if (v.updated) parts.push(`maj ${v.updated}`);
      meta.textContent = parts.join(" · ");
      info.appendChild(meta);
      row.appendChild(info);

      const actions = document.createElement("div");
      actions.className = "voice-actions";
      const bClone = document.createElement("button");
      bClone.type = "button";
      bClone.textContent = "🎙 Refaire le clone (8 s)";
      bClone.onclick = () => recloneVoice(v);
      const bReset = document.createElement("button");
      bReset.type = "button";
      bReset.className = "danger";
      bReset.textContent = "🗑 Reset";
      bReset.onclick = () => resetVoice(v);
      actions.appendChild(bClone);
      actions.appendChild(bReset);
      row.appendChild(actions);
      box.appendChild(row);
    }
    const hint = $("voice-list-hint");
    if (hint) hint.textContent = voices.length
      ? `${voices.length} voix clonée(s). « Refaire le clone » efface la voix puis capture 8 s du stream (le stream doit être en lecture).`
      : "Aucune voix clonée pour l'instant.";
  } catch (e) {
    const hint = $("voice-list-hint");
    if (hint) hint.textContent = "Liste des voix indisponible : " + e.message;
  }
}

async function resetVoice(v) {
  const label = v.streamer || v.voice;
  if (!confirm(`Effacer la voix clonée de « ${label} » ?`)) return;
  try {
    const r = await api("/api/voices/reset", {
      method: "POST",
      body: JSON.stringify({ streamer: v.streamer, voice: v.voice }),
    });
    log(`Voix « ${label} » réinitialisée` + (r.warning ? ` (${r.warning})` : "."));
    await loadSettings();
    await loadVoices();
  } catch (e) {
    log("Erreur reset voix : " + e.message);
  }
}

async function recloneVoice(v) {
  const streamer = v.streamer || v.voice;
  if (!confirm(`Refaire le clone de la voix de « ${streamer} » ?\nLa voix actuelle sera effacée puis 8 s du stream seront captées. Laisse le streamer parler.`)) return;
  const status = $("capture-status");
  if (status) status.textContent = "Reset puis capture (8 s)…";
  try {
    await api("/api/voices/reset", {
      method: "POST",
      body: JSON.stringify({ streamer: v.streamer, voice: v.voice }),
    });
    const r = await api("/api/capture_voice", {
      method: "POST",
      body: JSON.stringify({
        seconds: 8,
        source_device: $("source").value,
        streamer: v.streamer || v.voice,
      }),
    });
    if (status) status.textContent = r.warning || `Voix « ${r.voice} » recapturée (pic ${r.peak}).`;
    log(`Clone vocal refait : ${r.voice} (pic ${r.peak}).`);
    await loadSettings();
    await loadVoices();
  } catch (e) {
    if (status) status.textContent = "";
    log("Erreur recapture voix : " + e.message);
  }
}

async function start() {
  try {
    const streamer = $("streamer-name") ? $("streamer-name").value.trim() : "";
    if (streamer) localStorage.setItem("qtl_streamer", streamer);
    await api("/api/start", {
      method: "POST",
      body: JSON.stringify({
        source_device: $("source").value,
        output_device: $("output").value,
        streamer,
      }),
    });
    log(streamer ? `Démarrage pour « ${streamer} »…` : "Démarrage demandé…");
    setStreamerStatus(streamer ? `Préparation de la voix de « ${streamer} »…` : "");
    if (!playerActive) enablePlayer(true);
  } catch (e) {
    log("Erreur : " + e.message);
  }
}

async function stop() {
  const streamer = $("streamer-name") ? $("streamer-name").value.trim() : "";
  try {
    await api("/api/stop", { method: "POST", body: JSON.stringify({ streamer }) });
  } catch (e) {
    log("Erreur arrêt : " + e.message);
  }
  log("Arrêt demandé…");
  if (streamer) {
    setStreamerStatus(`Arrêt et enregistrement de « ${streamer} » avec sa voix clonée…`);
    // le clone (transcription + enregistrement Qwen) peut prendre quelques secondes
    for (const ms of [1200, 3500, 8000]) {
      setTimeout(() => { loadSettings().catch(() => {}); loadVoices(); }, ms);
    }
  }
}

function setStreamerStatus(text) {
  const el = $("streamer-status");
  if (el) el.textContent = text || "";
}

function handleVoiceEvent(v) {
  const name = v.streamer || "";
  if (v.status === "cloning") {
    setStreamerStatus(`Clonage automatique de « ${name} » en cours : laisse le streamer parler (10 s)…`);
  } else if (v.status === "ready") {
    setStreamerStatus(v.cloned || v.saved
      ? `Voix clonée « ${v.voice} » prête pour « ${name} ».`
      : `Voix « ${v.voice} » active pour « ${name} » (mémoire).`);
    loadSettings().catch(() => {});
    } else if (v.status === "skipped") {
    setStreamerStatus(`Clonage automatique désactivé : voix de « ${name} » non modifiée.`);
  } else if (v.status === "error") {
    setStreamerStatus(`Voix de « ${name} » non enregistrée : voir le journal.`);
    loadSettings().catch(() => {});
  }
}

/* --- changement de streamer : bascule de voix ou clonage automatique --- */
async function onStreamerChange() {
  const sn = $("streamer-name");
  if (!sn) return;
  const name = sn.value.trim();
  if (name) localStorage.setItem("qtl_streamer", name);
  if (!name) { setStreamerStatus(""); return; }
  try {
    const r = await api("/api/switch_streamer", {
      method: "POST",
      body: JSON.stringify({ streamer: name, source_device: $("source").value }),
    });
    if (r.idle) {
      setStreamerStatus(`« ${name} » enregistré : voix réutilisée ou clonée automatiquement au démarrage.`);
    } else if (r.reused) {
      setStreamerStatus(`Voix « ${r.voice} » déjà en mémoire : bascule immédiate.`);
    } else if (r.cloning) {
      setStreamerStatus(`Nouveau streamer « ${name} » : clonage automatique (10 s) — laisse-le parler…`);
    } else if (r.skipped) {
      setStreamerStatus(`« ${name} » : clonage automatique désactivé dans les réglages.`);
    }
  } catch (e) {
    setStreamerStatus("Changement de streamer impossible : " + e.message);
    log("Erreur changement de streamer : " + e.message);
  }
}

/* --- Écoute dans le navigateur : on recharge un WAV des dernières secondes --- */
function enablePlayer(auto) {
  if (playerActive) return;
  playerActive = true;
  audioEl = new Audio();
  audioEl.autoplay = false;
  audioEl.addEventListener("ended", () => setTimeout(loadNextChunk, 150));
  $("btn-listen").textContent = "⏸ Couper l'écoute ici";
  loadNextChunk();
  if (auto) log("Écoute navigateur activée (en plus de la sortie Windows).");
}

function disablePlayer() {
  playerActive = false;
  if (audioEl) { audioEl.pause(); audioEl = null; }
  $("btn-listen").textContent = "🔊 Activer l'écoute ici";
}

function loadNextChunk() {
  if (!playerActive) return;
  audioEl.src = "/audio.wav?seconds=4&t=" + Date.now();
  audioEl.play().catch(() => {
    // autoplay bloqué : l'utilisateur doit cliquer
    disablePlayer();
    log("Le navigateur a bloqué la lecture : clique sur « Activer l'écoute ici ».");
  });
}

/* ======================= Doublage de vidéos (multi-voix) ======================= */
const dubPlayer = { jobId: "", job: null, tracks: {}, segRows: [] };
let dubJob = null;
let dubUploading = false;
let dubUploadXhr = null;
let dubSeenBusy = false;
let dubAutoPlay = false;
const DUB_STATE_LABELS = {
  queued: "En file d'attente",
  running: "Doublage en cours",
  cancelling: "Annulation demandée",
  done: "Doublage terminé",
  error: "Échec du doublage",
  cancelled: "Doublage annulé",
};

function updateDubEngineBadge() {
  const badge = $("dub-engine-badge");
  const hint = $("dub-engine-hint");
  if (!badge) return;
  const sel = $("dub-engine") ? $("dub-engine").value : (settings.dub_engine || "auto");
  const has = !!settings.has_api_key;
  let label, detail;
  if (sel === "local") {
    label = "Qwen3-TTS local — sans clé";
    detail = "Doublage cloné en local (Qwen3-TTS + traduction locale + Whisper) : aucune clé API, tout reste sur l'ordinateur.";
  } else if (sel === "qwen_live") {
    if (has) {
      label = "Qwen / Alibaba LiveTranslate (clé DashScope détectée)";
      detail = "Le moteur Qwen / Alibaba LiveTranslate clonera les voix des locuteurs (clonage à chaque phrase).";
    } else {
      label = "Qwen / Alibaba LiveTranslate — clé requise (repli local)";
      detail = "Aucune clé DashScope : le doublage basculera automatiquement sur Qwen3-TTS local.";
    }
  } else if (has) {
    label = "Auto — Qwen / Alibaba LiveTranslate (clé détectée)";
    detail = "Clé DashScope détectée : le moteur Qwen / Alibaba LiveTranslate est utilisé ; en cas d'échec, le clone Qwen3-TTS local prend le relais.";
  } else {
    label = "Auto — Qwen3-TTS local (sans clé)";
    detail = "Aucune clé détectée : doublage 100 % local et gratuit (Qwen3-TTS + traduction locale + Whisper).";
  }
  badge.textContent = label;
  if (hint) hint.textContent = detail;
}

async function loadDubVoices() {
  const sel = $("dub-voice");
  if (!sel) return;
  const want = settings.dub_voice || "auto";
  sel.innerHTML = "";
  sel.appendChild(new Option("Auto — cloner chaque voix de la vidéo", "auto"));
  try {
    const r = await api("/api/voices");
    for (const v of r.voices || []) {
      if (!v.voice) continue;
      const who = v.streamer ? `${v.streamer} — ` : "";
      const state = v.in_qwen ? " ✓ prête" : " (à réenregistrer)";
      sel.appendChild(new Option(`${who}voix « ${v.voice} »${state}`, v.voice));
    }
  } catch (e) { /* la liste reste utilisable en mode auto */ }
  if (want && want !== "auto" && ![...sel.options].some((o) => o.value === want)) {
    sel.appendChild(new Option(`voix « ${want} » (hors ligne)`, want));
  }
  sel.value = want;
  if (![...sel.options].some((o) => o.value === sel.value)) sel.value = "auto";
}

function saveDubPrefs() {
  const patch = {};
  if ($("dub-target-language")) patch.dub_target_language = $("dub-target-language").value;
  if ($("dub-voice")) patch.dub_voice = $("dub-voice").value;
  if ($("dub-engine")) patch.dub_engine = $("dub-engine").value;
  Object.assign(settings, patch);
  updateDubEngineBadge();
  api("/api/settings", { method: "POST", body: JSON.stringify(patch) }).catch(() => {});
}

function dubDownloadName(job, ext) {
  const base = String(job.name || "video").replace(/\.[^.]+$/, "");
  return `${base}_${String(job.target_language || "vf").toUpperCase()}${ext}`;
}

function renderDubJob(job) {
  if (!job) return;
  dubJob = job;
  const state = job.state || "";
  const busy = ["queued", "running", "cancelling"].indexOf(state) >= 0;
  if (busy) dubSeenBusy = true;
  if (state === "done" && dubSeenBusy) {
    dubSeenBusy = false;
    dubAutoPlay = true;  // le doublage vient de finir : on lance la vidéo
  }
  const line = $("dub-status-line");
  const wrap = $("dub-progress-wrap");
  if (wrap) wrap.classList.remove("hidden");
  if ($("btn-dub-start")) $("btn-dub-start").disabled = busy || dubUploading;
  if ($("btn-dub-cancel")) $("btn-dub-cancel").disabled = !busy && !dubUploading;
  let text = "";
  if (state === "queued" || state === "running" || state === "cancelling") {
    text = `${DUB_STATE_LABELS[state] || state} — ${job.stage_label || ""} (${Math.round((job.progress || 0) * 100)} %)`;
  } else if (state === "done") {
    text = `Doublage terminé : ${(job.segments || []).length} réplique(s), ${(job.speakers || []).length} voix — ${job.engine_label || job.engine || ""}.`;
  } else if (state === "error") {
    text = `Doublage impossible : ${job.error || "erreur inconnue"}`;
  } else if (state === "cancelled") {
    text = "Doublage annulé.";
  }
  if (line) {
    line.textContent = text;
    line.className = "hint" + (state === "error" ? " error" : state === "done" ? " done" : "");
  }
  if (!dubUploading) {
    const bar = $("dub-progress-bar");
    if (bar) bar.style.width = Math.max(0, Math.min(100, Math.round((job.progress || 0) * 100))) + "%";
  }
  const steps = $("dub-steps");
  if (steps && Array.isArray(job.steps)) {
    steps.innerHTML = "";
    for (const s of job.steps) {
      const li = document.createElement("li");
      li.className = s.state || "pending";
      const ico = document.createElement("span");
      ico.className = "step-ico";
      ico.textContent = s.state === "done" ? "✓" : s.state === "active" ? "●" : s.state === "error" ? "✕" : "○";
      const lab = document.createElement("span");
      lab.textContent = s.label || s.id;
      li.appendChild(ico);
      li.appendChild(lab);
      steps.appendChild(li);
    }
  }
  const spkBox = $("dub-speakers");
  if (spkBox) {
    spkBox.innerHTML = "";
    for (const sp of (job.speakers || [])) {
      const chip = document.createElement("span");
      chip.className = "speaker-chip" + (sp.cloned ? " cloned" : (sp.note && sp.note !== "voix unique sélectionnée" ? " failed" : ""));
      const name = document.createElement("b");
      name.textContent = sp.label || sp.id;
      chip.appendChild(name);
      const meta = document.createElement("span");
      meta.className = "spk-meta";
      const bits = [];
      if (sp.voice) bits.push(`voix ${sp.voice}`);
      if (sp.cloned) bits.push("clone OK");
      if (sp.segments) bits.push(`${sp.segments} réplique(s)`);
      if (sp.speech_s) bits.push(`${Number(sp.speech_s).toFixed(1)} s`);
      if (sp.note) bits.push(sp.note);
      meta.textContent = bits.length ? " — " + bits.join(" · ") : "";
      chip.appendChild(meta);
      spkBox.appendChild(chip);
    }
  }
  const warns = $("dub-warnings");
  if (warns) {
    warns.innerHTML = "";
    for (const w of (job.warnings || [])) {
      const li = document.createElement("li");
      li.textContent = w;
      warns.appendChild(li);
    }
  }
  const logBox = $("dub-log");
  if (logBox) logBox.textContent = (job.log || []).join("\n");
  if (state === "done" && job.media) showDubPlayer(job);
}

function dubSourceFor(useOriginal) {
  const job = dubPlayer.job || {};
  const m = job.media || {};
  if (!m.has_video) {
    if (useOriginal) return m.original_url || m.audio_url || "";
    return m.audio_url || m.dubbed_url || m.original_url || "";
  }
  if (m.dubbed_is_video) {
    if (useOriginal) return m.original_url || m.dubbed_url;
    const wantLipsync = $("dub-lipsync") && $("dub-lipsync").checked && m.lipsync_url;
    return wantLipsync ? (m.lipsync_url || m.dubbed_url || m.original_url)
                       : (m.dubbed_url || m.original_url);
  }
  return m.original_url || m.dubbed_url || "";
}

function dubSyncTracks() {
  const video = $("dub-video");
  if (!video) return;
  const frOn = $("dub-sub-fr") ? $("dub-sub-fr").checked : false;
  const srcOn = $("dub-sub-src") ? $("dub-sub-src").checked : false;
  const tracks = dubPlayer.tracks || {};
  for (const t of video.querySelectorAll("track")) {
    const on = (t === tracks.fr && frOn) || (t === tracks.src && srcOn);
    try { if (t.track) t.track.mode = on ? "showing" : "disabled"; } catch (e) { /* piste pas encore prete */ }
  }
  try {
    for (let i = 0; i < video.textTracks.length; i++) {
      const tt = video.textTracks[i];
      const on = (tt.label === "VF" && frOn) || (tt.label === "Original" && srcOn);
      tt.mode = on ? "showing" : "disabled";
    }
  } catch (e) { /* ignore */ }
}

function dubFmtTime(t) {
  const s = Math.max(0, Math.floor(Number(t) || 0));
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

function dubSyncTranscriptVisibility() {
  const box = $("dub-transcript");
  if (!box) return;
  const on = $("dub-show-transcript") ? $("dub-show-transcript").checked : true;
  box.classList.toggle("hidden", !on);
  if (on) dubUpdateTranscriptActive();
}

function dubRenderTranscript(job) {
  const box = $("dub-transcript");
  dubPlayer.segRows = [];
  if (!box) return;
  box.innerHTML = "";
  const segs = (job && job.segments) || [];
  if (!segs.length) {
    const empty = document.createElement("div");
    empty.className = "tr-empty";
    empty.textContent = "Aucune réplique détectée.";
    box.appendChild(empty);
    return;
  }
  for (const seg of segs) {
    const row = document.createElement("div");
    row.className = "tr-row";
    row.dataset.start = String(seg.start || 0);
    row.dataset.end = String(seg.end || 0);
    const time = document.createElement("span");
    time.className = "tr-time";
    time.textContent = dubFmtTime(seg.start);
    const spk = document.createElement("span");
    spk.className = "tr-spk";
    const spe = (job.speakers || []).find((s) => s.id === seg.speaker);
    spk.textContent = spe ? (spe.label || seg.speaker) : (seg.speaker || "");
    const txt = document.createElement("div");
    const fr = document.createElement("div");
    fr.className = "tr-fr";
    fr.textContent = seg.fr || seg.src || "";
    txt.appendChild(fr);
    if (seg.src && seg.src !== seg.fr) {
      const src = document.createElement("div");
      src.className = "tr-src";
      src.textContent = seg.src;
      txt.appendChild(src);
    }
    row.appendChild(time);
    row.appendChild(spk);
    row.appendChild(txt);
    row.onclick = () => {
      const v = $("dub-video");
      if (!v) return;
      try { v.currentTime = Number(seg.start) || 0; } catch (e) { /* ignore */ }
    };
    box.appendChild(row);
    dubPlayer.segRows.push(row);
  }
  dubUpdateTranscriptActive();
}

function dubUpdateTranscriptActive() {
  const video = $("dub-video");
  const box = $("dub-transcript");
  if (!video || !box || box.classList.contains("hidden")) return;
  const rows = dubPlayer.segRows || [];
  if (!rows.length) return;
  const t = video.currentTime || 0;
  let active = null;
  for (const row of rows) {
    const a = parseFloat(row.dataset.start) || 0;
    const b = parseFloat(row.dataset.end) || a;
    const on = t >= a - 0.15 && t <= b + 0.15;
    row.classList.toggle("active", on);
    if (on && !active) active = row;
  }
  if (active) {
    const top = active.offsetTop;
    const bot = top + active.offsetHeight;
    if (top < box.scrollTop + 4) box.scrollTop = Math.max(0, top - 8);
    else if (bot > box.scrollTop + box.clientHeight - 4) box.scrollTop = bot - box.clientHeight + 8;
  }
}

function dubSetSource(useOriginal, keepTime = true) {
  const video = $("dub-video");
  if (!video) return;
  const url = dubSourceFor(useOriginal);
  if (!url) return;
  const cur = video.dataset.srcUrl || "";
  const t = keepTime ? (video.currentTime || 0) : 0;
  const wasPlaying = keepTime && cur && !video.paused && !video.ended;
  if (cur === url) { dubSyncTracks(); return; }
  video.dataset.srcUrl = url;
  if (keepTime && cur) {
    video.addEventListener("loadedmetadata", () => {
      try { if (t > 0) video.currentTime = t; } catch (e) { /* duree plus courte */ }
      dubSyncTracks();
    }, { once: true });
  }
  video.src = url;
  video.load();
  if (wasPlaying) video.play().catch(() => {});
  dubSyncTracks();
}

function showDubPlayer(job) {
  const wrap = $("dub-player-wrap");
  const video = $("dub-video");
  if (!wrap || !video) return;
  const m = job.media || {};
  if (!(m.dubbed_url || m.audio_url || m.original_url)) { wrap.classList.add("hidden"); return; }
  wrap.classList.remove("hidden");
  dubPlayer.job = job;
  const jid = job.job_id || job.id || "";
  $("dub-player-title").textContent = m.has_video
    ? `Lecteur vidéo — ${job.name || "vidéo"} (VF ${String(job.target_language || "").toUpperCase()})`
    : `Lecteur audio — ${job.name || "audio"} (VF ${String(job.target_language || "").toUpperCase()})`;
  const dl = $("dub-download");
  if (dl) {
    const href = m.dubbed_url || m.audio_url || "";
    dl.classList.toggle("hidden", !href);
    if (href) {
      dl.href = href + (href.indexOf("?") >= 0 ? "&" : "?") + "download=1";
      dl.setAttribute("download", dubDownloadName(job, m.has_video && m.dubbed_is_video ? ".mp4" : ".wav"));
    }
  }
  const dla = $("dub-download-audio");
  if (dla) {
    const href = m.audio_url || "";
    dla.classList.toggle("hidden", !href);
    if (href) {
      dla.href = href + (href.indexOf("?") >= 0 ? "&" : "?") + "download=1";
      dla.setAttribute("download", dubDownloadName(job, ".wav"));
    }
  }
  dubSyncTranscriptVisibility();
  if (dubPlayer.jobId === jid) return; // deja charge (memes medias)
  dubPlayer.jobId = jid;
  dubPlayer.tracks = {};
  video.querySelectorAll("track").forEach((t) => t.remove());
  dubRenderTranscript(job);
  if (m.vtt_fr_url) {
    const t = document.createElement("track");
    t.kind = "subtitles";
    t.label = "VF";
    t.srclang = job.target_language || "fr";
    t.src = m.vtt_fr_url;
    t.default = true;
    t.addEventListener("load", dubSyncTracks);
    video.appendChild(t);
    dubPlayer.tracks.fr = t;
  }
  if (m.vtt_src_url) {
    const t = document.createElement("track");
    t.kind = "subtitles";
    t.label = "Original";
    t.srclang = job.source_language || "und";
    t.src = m.vtt_src_url;
    t.addEventListener("load", dubSyncTracks);
    video.appendChild(t);
    dubPlayer.tracks.src = t;
  }
  let useOriginal = false;
  let hintExtra = "";
  if (m.has_video && !m.dubbed_is_video) {
    // montage video impossible : on joue la video d'origine avec les sous-titres VF
    useOriginal = true;
    hintExtra = " Le montage vidéo n'a pas pu être créé : la vidéo d'origine est jouée avec les sous-titres VF, et la VF audio reste téléchargeable ci-dessus.";
  }
  if ($("dub-use-original")) $("dub-use-original").checked = useOriginal;
  if ($("dub-lipsync")) {
    $("dub-lipsync").checked = !!m.has_lipsync;
    $("dub-lipsync").disabled = !m.lipsync_url && !m.has_lipsync;
  }
  if ($("dub-sub-fr")) $("dub-sub-fr").checked = true;
  if ($("dub-sub-src")) $("dub-sub-src").checked = false;
  dubSetSource(useOriginal, false);
  dubSyncTracks();
  video.playbackRate = ($("dub-rate") && parseFloat($("dub-rate").value)) || 1;
  const hint = $("dub-player-hint");
  if (hint) {
    hint.textContent = "Le lecteur intégré gère lecture/pause, avance/retour, volume, vitesse, plein écran et image dans l'image (PiP). "
      + "Bascule « Audio original » pour comparer VO et VF." + hintExtra;
  }
  if (dubAutoPlay) {
    dubAutoPlay = false;
    try { wrap.scrollIntoView({ behavior: "smooth", block: "start" }); } catch (e) { /* ignore */ }
    const p = video.play();
    if (p && p.catch) p.catch(() => { /* lecture auto bloquée par le navigateur : bouton play */ });
  }
}

async function refreshDubStatus() {
  try {
    const r = await api("/api/dub/status");
    if (r.job) renderDubJob(r.job);
    else if ($("btn-dub-cancel")) $("btn-dub-cancel").disabled = true;
    return r;
  } catch (e) {
    return null;
  }
}

function setDubLine(text, cls) {
  const line = $("dub-status-line");
  if (!line) return;
  line.textContent = text || "";
  line.className = "hint" + (cls ? " " + cls : "");
}

async function startDub() {
  const fileInput = $("dub-file");
  const file = fileInput && fileInput.files && fileInput.files[0];
  const localPath = $("dub-path") ? $("dub-path").value.trim() : "";
  const url = $("dub-url") ? $("dub-url").value.trim() : "";
  const target = $("dub-target-language") ? $("dub-target-language").value : (settings.dub_target_language || "fr");
  const voice = $("dub-voice") ? $("dub-voice").value : "auto";
  const engine = $("dub-engine") ? $("dub-engine").value : "auto";
  const lipsync = $("dub-lipsync") ? $("dub-lipsync").checked
    : ($("dub-lipsync-dub") ? $("dub-lipsync-dub").checked : false);
  if (dubUploading) return;
  if (!file && !localPath && !url) {
    setDubLine("Choisis d'abord un fichier, une URL de vidéo, ou un chemin local (dans « Fichier déjà présent sur disque »).", "error");
    return;
  }
  // memorise les choix pour la prochaine fois
  api("/api/settings", {
    method: "POST",
    body: JSON.stringify({ dub_target_language: target, dub_voice: voice, dub_engine: engine,
                           dub_lipsync: lipsync }),
  }).catch(() => {});
  Object.assign(settings, { dub_target_language: target, dub_voice: voice, dub_engine: engine,
                            dub_lipsync: lipsync });
  updateDubEngineBadge();
  const oldVideo = $("dub-video");
  if (oldVideo) oldVideo.pause();
  if ($("dub-player-wrap")) $("dub-player-wrap").classList.add("hidden");

  if (file) {
    dubUploading = true;
    if ($("btn-dub-start")) $("btn-dub-start").disabled = true;
    if ($("btn-dub-cancel")) $("btn-dub-cancel").disabled = false;
    if ($("dub-progress-wrap")) $("dub-progress-wrap").classList.remove("hidden");
    setDubLine(`Import de « ${file.name} » (${(file.size / 1048576).toFixed(1)} Mo)…`);
    const bar = $("dub-progress-bar");
    if (bar) bar.style.width = "0%";
    if ($("dub-steps")) $("dub-steps").innerHTML = "";
    if ($("dub-speakers")) $("dub-speakers").innerHTML = "";
    if ($("dub-warnings")) $("dub-warnings").innerHTML = "";
    if ($("dub-log")) $("dub-log").textContent = "";
    const params = new URLSearchParams({ name: file.name, target_language: target, voice: voice, engine: engine });
    const xhr = new XMLHttpRequest();
    dubUploadXhr = xhr;
    xhr.open("POST", "/api/dub/upload?" + params.toString());
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const f = e.loaded / e.total;
      if (bar) bar.style.width = Math.round(f * 100) + "%";
      setDubLine(`Import de « ${file.name} » : ${Math.round(f * 100)} % (${(e.loaded / 1048576).toFixed(1)} / ${(e.total / 1048576).toFixed(1)} Mo)…`);
    };
    xhr.onload = () => {
      dubUploading = false;
      dubUploadXhr = null;
      if ($("btn-dub-start")) $("btn-dub-start").disabled = false;
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); } catch (e) { /* reponse vide */ }
      if (xhr.status >= 200 && xhr.status < 300 && data.ok) {
        log(`Doublage lancé : « ${file.name} » — ${(data.job && (data.job.engine_label || data.job.engine)) || "moteur auto"}.`);
        if (data.job) renderDubJob(data.job);
      } else {
        const msg = data.error || `HTTP ${xhr.status}`;
        setDubLine("Import impossible : " + msg, "error");
        log("Doublage impossible : " + msg);
      }
    };
    xhr.onerror = () => {
      dubUploading = false;
      dubUploadXhr = null;
      if ($("btn-dub-start")) $("btn-dub-start").disabled = false;
      if ($("btn-dub-cancel")) $("btn-dub-cancel").disabled = true;
      setDubLine("Import interrompu (connexion au portail perdue).", "error");
      log("Erreur : import du fichier interrompu.");
    };
    xhr.onabort = () => {
      dubUploading = false;
      dubUploadXhr = null;
      if ($("btn-dub-start")) $("btn-dub-start").disabled = false;
      if ($("btn-dub-cancel")) $("btn-dub-cancel").disabled = true;
      setDubLine("Import annulé.");
      log("Import annulé.");
    };
    xhr.send(file);
    return;
  }
  if (url) {
    if ($("btn-dub-start")) $("btn-dub-start").disabled = true;
    if ($("btn-dub-cancel")) $("btn-dub-cancel").disabled = true;
    if ($("dub-progress-wrap")) $("dub-progress-wrap").classList.remove("hidden");
    setDubLine("Téléchargement de la vidéo depuis l'URL…");
    const bar = $("dub-progress-bar");
    if (bar) bar.style.width = "0%";
    try {
      const r = await api("/api/dub/url", {
        method: "POST",
        body: JSON.stringify({ url: url, target_language: target, voice: voice, engine: engine, lipsync: lipsync }),
      });
      log(`Doublage lancé : « ${(r.job && r.job.name) || url} ».`);
      if (r.job) renderDubJob(r.job);
    } catch (e) {
      setDubLine("Import URL impossible : " + e.message, "error");
      log("Erreur import URL : " + e.message);
      if ($("btn-dub-start")) $("btn-dub-start").disabled = false;
    }
    return;
  }
  try {
    const r = await api("/api/dub/start", {
      method: "POST",
      body: JSON.stringify({ path: localPath, target_language: target, voice: voice, engine: engine, lipsync: lipsync }),
    });
    log(`Doublage lancé : « ${(r.job && r.job.name) || localPath} ».`);
    if (r.job) renderDubJob(r.job);
  } catch (e) {
    setDubLine("Doublage impossible : " + e.message, "error");
    log("Erreur doublage : " + e.message);
  }
}

async function cancelDub() {
  if (dubUploading && dubUploadXhr) {
    dubUploadXhr.abort();
    return;
  }
  try {
    const r = await api("/api/dub/cancel", { method: "POST", body: JSON.stringify({}) });
    if (!r.cancelled) log("Aucun doublage en cours à annuler.");
  } catch (e) {
    log("Erreur annulation doublage : " + e.message);
  }
}

function wireDubUi() {
  if ($("btn-dub-start")) $("btn-dub-start").onclick = startDub;
  if ($("btn-dub-cancel")) $("btn-dub-cancel").onclick = cancelDub;
  if ($("dub-target-language")) $("dub-target-language").onchange = saveDubPrefs;
  if ($("dub-voice")) $("dub-voice").onchange = saveDubPrefs;
  if ($("dub-engine")) $("dub-engine").onchange = saveDubPrefs;
  const video = $("dub-video");
  if (video) {
    video.addEventListener("loadedmetadata", dubSyncTracks);
    video.addEventListener("loadeddata", dubSyncTracks);
    video.addEventListener("timeupdate", dubUpdateTranscriptActive);
    video.addEventListener("seeked", dubUpdateTranscriptActive);
  }
  if ($("dub-sub-fr")) $("dub-sub-fr").onchange = dubSyncTracks;
  if ($("dub-sub-src")) $("dub-sub-src").onchange = dubSyncTracks;
  if ($("dub-show-transcript")) $("dub-show-transcript").onchange = dubSyncTranscriptVisibility;
  if ($("dub-use-original")) $("dub-use-original").onchange = (e) => dubSetSource(e.target.checked, true);
  if ($("dub-lipsync")) $("dub-lipsync").onchange = () => dubSetSource($("dub-use-original") ? $("dub-use-original").checked : false, true);
  if ($("dub-lipsync-dub")) $("dub-lipsync-dub").onchange = (e) => {
    if ($("dub-lipsync")) $("dub-lipsync").checked = e.target.checked;
  };
  if ($("dub-lipsync")) $("dub-lipsync").addEventListener("change", (e) => {
    if ($("dub-lipsync-dub")) $("dub-lipsync-dub").checked = e.target.checked;
  });
  if ($("dub-rate")) $("dub-rate").onchange = (e) => {
    const v = $("dub-video");
    if (v) v.playbackRate = parseFloat(e.target.value) || 1;
  };
  if ($("btn-dub-playpause")) $("btn-dub-playpause").onclick = () => {
    const v = $("dub-video");
    if (!v || !v.src) return;
    if (v.paused) v.play().catch(() => {});
    else v.pause();
  };
  if ($("btn-dub-back")) $("btn-dub-back").onclick = () => {
    const v = $("dub-video");
    if (v) v.currentTime = Math.max(0, (v.currentTime || 0) - 10);
  };
  if ($("btn-dub-fwd")) $("btn-dub-fwd").onclick = () => {
    const v = $("dub-video");
    if (!v) return;
    const d = isFinite(v.duration) ? v.duration : Infinity;
    v.currentTime = Math.min(d, (v.currentTime || 0) + 10);
  };
  if ($("btn-dub-pip")) $("btn-dub-pip").onclick = async () => {
    const v = $("dub-video");
    if (!v) return;
    try {
      if (document.pictureInPictureElement) await document.exitPictureInPicture();
      else if (v.requestPictureInPicture) await v.requestPictureInPicture();
      else log("Image dans l'image (PiP) non prise en charge par ce navigateur.");
    } catch (e) {
      log("PiP impossible : " + e.message);
    }
  };
  if ($("btn-dub-fullscreen")) $("btn-dub-fullscreen").onclick = () => {
    const v = $("dub-video");
    if (!v) return;
    try {
      if (document.fullscreenElement) document.exitFullscreen();
      else if (v.requestFullscreen) v.requestFullscreen();
      else if (v.webkitEnterFullscreen) v.webkitEnterFullscreen();
    } catch (e) {
      log("Plein écran impossible : " + e.message);
    }
  };
}

function connectEvents() {
  if (src) src.close();
  src = new EventSource("/api/events");
  src.onmessage = (ev) => {
    let m;
    try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type === "snapshot") {
      setState(m.state || "idle");
      if (m.caption) setCaption(m.caption);
      if (m.dub) renderDubJob(m.dub);
      else refreshDubStatus();
    } else if (m.type === "dub") {
      if (m.job) renderDubJob(m.job);
    } else if (m.type === "state") {
      setState(m.state, m.detail);
      if (m.state === "idle") setCaption({ fr: "—" });
    } else if (m.type === "caption") {
      setCaption(m);
    } else if (m.type === "usage") {
      $("usage-line") && ($("usage-line").textContent = JSON.stringify(m));
    } else if (m.type === "voice") {
      handleVoiceEvent(m);
    } else if (m.type === "log" || m.type === "error") {
      log(m.msg);
    }
  };
  src.onerror = () => log("Connexion à l'interface perdue, reconnexion…");
}

window.addEventListener("DOMContentLoaded", async () => {
  try {
    await loadSettings();
  } catch (e) {
    log("Erreur de chargement des réglages : " + e.message);
  }
  try {
    await loadDevices();
  } catch (e) {
    log("Erreur de chargement des périphériques : " + e.message);
  }
  initAppearance();
  if ($("ui-language")) {
    $("ui-language").onchange = () => {
      const lang = $("ui-language").value;
      applyUiLanguage(lang);
      api("/api/settings", { method: "POST", body: JSON.stringify({ ui_language: lang }) }).catch(() => {});
    };
  }
  wireDubUi();
  refreshDubStatus();
  connectEvents();

  const sn = $("streamer-name");
  if (sn) {
    sn.value = localStorage.getItem("qtl_streamer") || settings.last_streamer || "";
    sn.addEventListener("change", onStreamerChange);
  }

  $("btn-start").onclick = start;
  $("btn-stop").onclick = stop;
  $("btn-listen").onclick = () => (playerActive ? disablePlayer() : enablePlayer(false));
  $("show-src").onchange = (e) => $("caption-src").classList.toggle("hidden", !e.target.checked);
  if ($("local_voice_filter")) $("local_voice_filter").onchange = (e) => {
    settings.local_voice_filter = e.target.checked;
    api("/api/settings", { method: "POST", body: JSON.stringify({ local_voice_filter: e.target.checked }) }).catch(() => {});
  };
  if ($("local_voice_filter_threshold")) $("local_voice_filter_threshold").onchange = (e) => {
    const v = parseFloat(e.target.value) || 0.40;
    settings.local_voice_filter_threshold = v;
    api("/api/settings", { method: "POST", body: JSON.stringify({ local_voice_filter_threshold: v }) }).catch(() => {});
  };
  $("source").onchange = () => api("/api/settings", { method: "POST", body: JSON.stringify({ source_device: $("source").value }) });
  $("output").onchange = () => api("/api/settings", { method: "POST", body: JSON.stringify({ output_device: $("output").value }) });
  $("provider").onchange = toggleProvider;
  if ($("translate_backend")) $("translate_backend").onchange = () => {
    $("translate_model") && ($("translate_model").value = "");
    updateTranslateHint();
  };
  if ($("btn-refresh-voices")) $("btn-refresh-voices").onclick = loadVoices;
  $("btn-open-fish").onclick = () => openPage("fish");
  $("btn-open-key").onclick = () => openPage("elevenlabs");
  $("btn-open-alibaba").onclick = () => openPage("alibaba");

  $("btn-capture-voice").onclick = async () => {
    const btn = $("btn-capture-voice");
    btn.disabled = true;
    $("capture-status").textContent = "Capture en cours (8 s)… laisse le streamer parler.";
    try {
      const r = await api("/api/capture_voice", {
        method: "POST",
        body: JSON.stringify({
          seconds: 8,
          source_device: $("source").value,
          streamer: $("streamer-name") ? $("streamer-name").value.trim() : "",
        }),
      });
      $("capture-status").textContent = r.warning || `Voix « ${r.voice} » captée (pic ${r.peak}).`;
      log(`Clone vocal prêt : ${r.voice} (pic ${r.peak}).`);
      await loadSettings();
      await loadVoices();
    } catch (e) {
      $("capture-status").textContent = "";
      log("Erreur capture : " + e.message);
    } finally {
      btn.disabled = false;
    }
  };

  $("form").onsubmit = async (e) => {
    e.preventDefault();
    const patch = {
      provider: $("provider").value,
      target_language: $("target_language").value,
      save_translation: $("save_translation").checked,
      allow_same_device: $("allow_same_device").checked,
      demo: $("demo").checked,
      // Qwen
      workspace_id: $("workspace_id").value.trim(),
      endpoint_override: $("endpoint_override").value.trim(),
      region: $("region").value,
      voice_clone: $("voice_clone").checked,
      voice_clone_frequency: $("voice_clone_frequency").value,
      hotwords: parseHotwords($("hotwords").value),
      // ElevenLabs
      elevenlabs_voice_id: $("elevenlabs_voice_id").value.trim(),
      elevenlabs_model: $("elevenlabs_model").value,
      elevenlabs_endpoint_override: $("elevenlabs_endpoint_override").value.trim(),
      // Fish Audio
      fish_voice_id: $("fish_voice_id").value.trim(),
      fish_model: $("fish_model").value,
      fish_latency: $("fish_latency").value,
      fish_endpoint_override: $("fish_endpoint_override").value.trim(),
      // Local (gratuit, sans cle)
      local_asr_engine: $("local_asr_engine").value,
      local_asr_model: $("local_asr_model").value,
      local_whisper_model: $("local_whisper_model").value,
      local_tts_engine: $("local_tts_engine").value,
      auto_clone_streamer: $("auto_clone_streamer") ? $("auto_clone_streamer").checked : true,
      local_reference_wav: $("local_reference_wav").value.trim(),
      local_qwen_url: $("local_qwen_url").value.trim(),
      local_qwen_model: $("local_qwen_model") ? $("local_qwen_model").value : "auto",
      local_qwen_similarity: $("local_qwen_similarity") ? $("local_qwen_similarity").value : "auto",
      local_qwen_voice: $("local_qwen_voice").value.trim(),
      local_qwen_autostart: $("local_qwen_autostart").checked,
      local_device: $("local_device").value,
      translate_backend: $("translate_backend") ? $("translate_backend").value : "auto",
      translate_model: $("translate_model") ? $("translate_model").value : "",
    };
    if ($("translate_api_key") && $("translate_api_key").value.trim()
        && ["auto", "argos"].indexOf(patch.translate_backend) < 0) {
      patch.translate_api_key_provider = patch.translate_backend;
      patch.translate_api_key_value = $("translate_api_key").value.trim();
    }
    if ($("local_voice_filter")) patch.local_voice_filter = $("local_voice_filter").checked;
    if ($("local_voice_filter_threshold")) patch.local_voice_filter_threshold = parseFloat($("local_voice_filter_threshold").value) || 0.40;
    if ($("api_key").value.trim()) patch.api_key = $("api_key").value.trim();
    if ($("elevenlabs_api_key").value.trim()) patch.elevenlabs_api_key = $("elevenlabs_api_key").value.trim();
    if ($("fish_api_key").value.trim()) patch.fish_api_key = $("fish_api_key").value.trim();
    try {
      await api("/api/settings", { method: "POST", body: JSON.stringify(patch) });
      $("api_key").value = "";
      $("elevenlabs_api_key").value = "";
      $("fish_api_key").value = "";
      if ($("translate_api_key")) $("translate_api_key").value = "";
      await loadSettings();
      log("Réglages enregistrés.");
    } catch (err) {
      log("Erreur : " + err.message);
    }
  };
});
