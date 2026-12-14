"use strict";

// ---------- Элементы страницы ----------
const el = {
  messages: document.getElementById("messages"),
  form: document.getElementById("composer"),
  input: document.getElementById("msgInput"),
  sendBtn: document.getElementById("sendBtn"),
  stats: document.getElementById("stats"),
  weights: document.getElementById("weights"),
  log: document.getElementById("log"),
  period: document.getElementById("periodLabel"),
  activity: document.getElementById("activity"),
  flags: document.getElementById("flags"),
  status: document.getElementById("statusLine"),
  mode: document.getElementById("modeBadge"),
  timeSelect: document.getElementById("timeSelect"),
  skipBtn: document.getElementById("skipBtn"),
  resetBtn: document.getElementById("resetBtn"),
  stage: document.getElementById("stage"),
  speech: document.getElementById("speech"),
  speechText: document.getElementById("speechText"),
  stageCaption: document.getElementById("stageCaption"),
  micBtn: document.getElementById("micBtn"),
  voiceBtn: document.getElementById("voiceBtn"),
};

const STAT_ICONS = { satiety: "🍗", energy: "⚡", mood: "😺", trust: "🤝" };
const TONE_ICONS = { kind: "💛", neutral: "💬", rude: "💢" };
const SIGNAL_NAMES = { budashka: "«Будашка»", kind: "ласка", praise: "похвала", rude: "грубость", food: "еда" };

let busy = false;

// Мини-мордочка Черныша для аватарок (эмодзи 🐈‍⬛ на Windows 10 распадается на 🐈 + ⬛)
const CAT_ICON = `<svg viewBox="0 0 40 40" aria-hidden="true"><path d="M7 16L6 3l11 8zM33 16l1-13-11 8z" fill="#1d1d24" stroke="#1d1d24" stroke-width="3" stroke-linejoin="round"/><ellipse cx="20" cy="22" rx="15" ry="13" fill="#1d1d24"/><ellipse cx="14.5" cy="21" rx="3.2" ry="3.6" fill="#f0c24b"/><ellipse cx="25.5" cy="21" rx="3.2" ry="3.6" fill="#f0c24b"/><ellipse cx="14.5" cy="21.3" rx="1.2" ry="2.6" fill="#0d0d10"/><ellipse cx="25.5" cy="21.3" rx="1.2" ry="2.6" fill="#0d0d10"/><path d="M18.5 26h3l-1.5 1.8z" fill="#8a5a66"/></svg>`;

// ---------- Визуальный Черныш ----------
// Настроение выбирает позу и анимации: атрибут data-mood на сцене (см. style.css).
const MOOD_CAPTIONS = {
  normal: "сидит и наблюдает за тобой",
  content: "доволен — жмурится и мурчит",
  hungry: "голоден — жалобно смотрит и мяукает",
  offended: "обиделся — прижал уши и отвернулся",
  sleep: "сонный — дремлет, Zzz…",
  playful: "игривый — охотится на клубок",
  ritual: "утренний ритуал — бодается и мнёт лапками",
  feed: "ест из миски",
  pet: "жмурится от удовольствия",
  play: "ловит клубок",
  rub: "мурчит и трётся о ноги",
  joy: "радуется — глаза-блюдца!",
  yawn: "сладко зевает",
};
const ACTION_ANIMATION_MS = 3000;
const REACTION_MS = 4000;

// Реакция на ответ: картинка показывает то, что кот написал в *звёздочках*.
// Порядок важен: сверху — самые заметные действия.
const REACTIONS = [
  [/тр[её]тся|трусь|об ноги|о ноги/, "rub"],
  [/блюдц|подбега|хвост трубой|подпрыг|радост/, "joy"],
  [/отвора|спиной|фыр|под диван|уходит/, "offended"],
  [/бода|мн[её]т|мну/, "ritual"],
  [/зева|потягива/, "yawn"],
  [/охот|прыга|прыжок|ловит|попал|нос[иь]тся|засад/, "play"],
  [/мурч|мрр|урч|жмур|моргает/, "content"],
  [/(^|[^а-яё])ест([^а-яё]|$)|хрум|миск|облизыва/, "feed"],
];

function reactionFor(reply, analysis) {
  const text = reply.toLowerCase();
  for (const [pattern, pose] of REACTIONS) {
    if (pattern.test(text)) return pose;
  }
  if (analysis && analysis.found.budashka.length) return "joy";
  if (analysis && analysis.tone === "kind") return "content";
  return null; // ничего особенного — остаётся обычная поза по состоянию
}
let currentMood = "normal";
let actionTimer = null;

// Порядок важен: обида сильнее голода, голод сильнее сна и т. д.
function computeMood(state) {
  const s = {};
  Object.entries(state.stats).forEach(([key, v]) => { s[key] = v.value; });
  const period = state.period.key;
  if (state.flags.offended || s.trust < 25) return "offended";
  if (state.flags.ritual) return "ritual";
  if (s.satiety < 25) return "hungry";
  if (period === "day" || s.energy < 20 || (period === "night" && s.energy < 40)) return "sleep";
  if (period === "evening" || period === "night") return "playful";
  if (s.mood >= 70 && s.satiety >= 50) return "content";
  return "normal";
}

function showMood(mood) {
  if (el.stage.dataset.mood === mood) return;
  el.stage.dataset.mood = mood;
  el.stageCaption.textContent = `Черныш ${MOOD_CAPTIONS[mood] || ""}`;
}

function applyMood(state) {
  currentMood = computeMood(state);
  if (!actionTimer) showMood(currentMood); // пока идёт анимация кнопки — не перебиваем её
}

function playAction(action, duration = ACTION_ANIMATION_MS) {
  clearTimeout(actionTimer);
  el.stage.dataset.mood = "normal";   // сброс, чтобы анимация началась заново
  void el.stage.offsetWidth;
  showMood(action);
  actionTimer = setTimeout(() => {
    actionTimer = null;
    showMood(currentMood);
  }, duration);
}

function setSpeech(text, thinking = false) {
  el.speech.classList.toggle("thinking", thinking);
  el.speechText.innerHTML = thinking ? escapeHtml(text) : formatCatText(text);
  el.speech.classList.remove("pop");
  void el.speech.offsetWidth;
  el.speech.classList.add("pop");
}

// ---------- Связь с сервером ----------
async function api(path, body) {
  const options = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const res = await fetch(path, options);
  if (!res.ok) {
    let message = `Ошибка сервера (${res.status})`;
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch (_) { /* ответ не JSON — оставляем общее сообщение */ }
    const error = new Error(message);
    error.status = res.status;   // 429 — превышен лимит сообщений в час
    throw error;
  }
  return res.json();
}

// ---------- Вспомогательное ----------
function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// *действия* в звёздочках выделяем курсивом
function formatCatText(text) {
  return escapeHtml(text).replace(/\*([^*\n]+)\*/g, '<em class="act">*$1*</em>');
}

function signed(n) {
  const v = Math.round(n * 10) / 10;
  const abs = String(Math.abs(v)).replace(".", ",");
  return (v > 0 ? "+" : "−") + abs;
}

const fmtW = (n) => Number(n).toFixed(2);

function scrollDown() {
  el.messages.scrollTop = el.messages.scrollHeight;
}

function setBusy(value) {
  busy = value;
  document.querySelectorAll("button, input, select").forEach((node) => { node.disabled = value; });
}

// ---------- Чат ----------
function addMessage(role, text, kind) {
  const row = document.createElement("div");
  if (role === "cat") {
    row.className = "msg cat";
    row.innerHTML = `<div class="msg-avatar">${CAT_ICON}</div>
      <div class="msg-body"><div class="bubble">${formatCatText(text)}</div></div>`;
  } else if (role === "user" && kind !== "action") {
    row.className = "msg user";
    row.innerHTML = `<div class="msg-body"><div class="bubble">${escapeHtml(text)}</div></div>`;
  } else {
    row.className = "msg system";
    row.innerHTML = `<div class="pill">${formatCatText(text)}</div>`;
  }
  el.messages.appendChild(row);
  scrollDown();
  return row;
}

function addMeta(row, html) {
  const body = row.querySelector(".msg-body") || row;
  const meta = document.createElement("div");
  meta.className = "meta";
  meta.innerHTML = html;
  body.appendChild(meta);
  scrollDown();
}

// Значки изменений под ответом кота
function changeChips(changes) {
  return changes
    .filter((c) => c.type === "stat" || c.type === "weight")
    .map((c) => {
      if (c.type === "stat") {
        const cls = c.delta > 0 ? "up" : "down";
        return `<span class="chip ${cls}" title="${escapeHtml(c.reason)}">${STAT_ICONS[c.key] || ""} ${escapeHtml(c.label)} ${signed(c.delta)}</span>`;
      }
      return `<span class="chip weight" title="${escapeHtml(c.reason)}">вес ${escapeHtml(c.label)} ${fmtW(c.old)}→${fmtW(c.value)}</span>`;
    })
    .join("");
}

function modeChip(mode, note) {
  if (mode === "gemini") return '<span class="chip mode">🤖 Gemini</span>';
  if (mode === "offline") return `<span class="chip mode" title="${escapeHtml(note || "")}">📦 офлайн-фраза</span>`;
  return '<span class="chip mode">🎬 реакция на действие</span>';
}

function showTyping() {
  const row = document.createElement("div");
  row.className = "msg cat typing";
  row.id = "typing";
  row.innerHTML = `<div class="msg-avatar">${CAT_ICON}</div>
    <div class="msg-body"><div class="bubble">*дёргает ухом и думает…*</div></div>`;
  el.messages.appendChild(row);
  scrollDown();
}

function hideTyping() {
  const node = document.getElementById("typing");
  if (node) node.remove();
}

function renderHistory(history) {
  el.messages.innerHTML = "";
  const lastCat = history.filter((item) => item.role === "cat").pop();
  setSpeech(lastCat ? lastCat.text : "*потягивается* Мрр? Поговори со мной.");
  if (!history.length) {
    addMessage("system", "Это Черныш. Напиши ему что-нибудь или нажми кнопку внизу 🐾");
    return;
  }
  history.forEach((item) => addMessage(item.role, item.text, item.kind));
}

// ---------- Панель состояния ----------
function renderStats(stats, changes) {
  const deltas = {};
  changes.forEach((c) => {
    if (c.type === "stat") deltas[c.key] = (deltas[c.key] || 0) + c.delta;
  });

  Object.entries(stats).forEach(([key, s]) => {
    let row = el.stats.querySelector(`[data-key="${key}"]`);
    if (!row) {
      row = document.createElement("div");
      row.className = "stat";
      row.dataset.key = key;
      row.innerHTML = `<div class="stat-head"><span>${STAT_ICONS[key]} ${escapeHtml(s.label)}</span>
        <span class="stat-val"></span></div>
        <div class="bar"><div class="fill" style="width:0%"></div></div>`;
      el.stats.appendChild(row);
    }
    const d = deltas[key];
    const deltaHtml = d ? ` <em class="delta ${d > 0 ? "up" : "down"}">${signed(d)}</em>` : "";
    row.querySelector(".stat-val").innerHTML = `${s.value}${deltaHtml}`;
    row.querySelector(".fill").style.width = `${s.value}%`;
    row.setAttribute("aria-label", `${s.label}: ${s.value} из 100`);
    flash(row, d);
  });
}

function flash(node, delta) {
  node.classList.remove("flash-up", "flash-down");
  if (!delta) return;
  void node.offsetWidth; // перезапуск анимации
  node.classList.add(delta > 0 ? "flash-up" : "flash-down");
}

function renderWeights(weights, changes) {
  const changed = {};
  changes.forEach((c) => { if (c.type === "weight") changed[c.key] = c.delta; });

  el.weights.innerHTML = weights.map((w) => {
    let tag = '<span class="w-tag normal">обычный</span>';
    if (w.value < 1) tag = '<span class="w-tag low">ослаблен</span>';
    if (w.value > 1) tag = '<span class="w-tag high">усилен</span>';
    return `<tr data-key="${w.key}">
      <td>${escapeHtml(w.label)}<span class="w-hint">${escapeHtml(w.hint)}</span></td>
      <td class="w-val">${fmtW(w.value)}<br>${tag}</td>
    </tr>`;
  }).join("");

  Object.entries(changed).forEach(([key, d]) => {
    const row = el.weights.querySelector(`tr[data-key="${key}"]`);
    if (row) flash(row, d);
  });
}

function logEntryHtml(e) {
  const time = `<span class="time">${escapeHtml(e.time)}</span>`;
  const why = `<span class="why">— ${escapeHtml(e.reason)}</span>`;
  if (e.type === "stat") {
    const cls = e.delta > 0 ? "up" : "down";
    return `${time}${STAT_ICONS[e.key] || ""} <b>${escapeHtml(e.label)}</b> <span class="${cls}">${signed(e.delta)}</span> → ${e.value} ${why}`;
  }
  if (e.type === "weight") {
    const cls = e.delta > 0 ? "up" : "down";
    return `${time}⚖️ Вес <b>${escapeHtml(e.label)}</b> <span class="${cls}">${fmtW(e.old)} → ${fmtW(e.value)}</span> ${why}`;
  }
  return `${time}${escapeHtml(e.reason)}`;
}

function renderLog(log, freshCount) {
  if (!log.length) {
    el.log.innerHTML = '<li class="log-empty">Пока ничего не менялось. Покорми, погладь или напиши коту.</li>';
    return;
  }
  const items = log.slice().reverse();
  el.log.innerHTML = items
    .map((e, i) => `<li class="${e.type}${i < freshCount ? " fresh" : ""}">${logEntryHtml(e)}</li>`)
    .join("");
  el.log.scrollTop = 0;
}

function renderMode(state) {
  const badge = el.mode;
  badge.classList.remove("online", "offline");
  if (state.last_mode === "gemini") {
    badge.textContent = "🤖 Gemini";
    badge.classList.add("online");
    badge.title = "Последний ответ сгенерировал Gemini";
  } else if (state.last_mode === "offline") {
    badge.textContent = "📦 Офлайн-режим";
    badge.classList.add("offline");
    badge.title = state.last_mode_note ? `Причина: ${state.last_mode_note}` : "";
  } else if (state.gemini_configured) {
    badge.textContent = "🤖 Gemini подключён";
    badge.classList.add("online");
    badge.title = "Ключ найден. Если Gemini не ответит — включится офлайн-режим.";
  } else {
    badge.textContent = "📦 Офлайн-режим";
    badge.classList.add("offline");
    badge.title = "Ключ GEMINI_API_KEY не задан — кот отвечает заготовленными фразами.";
  }
}

function renderState(state, changes = []) {
  const p = state.period;
  const manual = state.time_override !== "auto" ? " · ручной режим" : "";
  el.status.textContent = `${p.icon} ${p.label} · ${state.clock}${manual}`;
  el.period.textContent = `${p.icon} ${p.label}${manual}`;
  el.activity.textContent = `Сейчас: ${state.activity}`;

  const flags = [];
  if (state.flags.ritual) flags.push('<span class="flag ritual">🌅 Утренний ритуал: требует еды</span>');
  if (state.flags.offended) flags.push('<span class="flag offended">😾 Обижен</span>');
  if (state.flags.hungry) flags.push('<span class="flag">🍽 Голоден</span>');
  if (state.flags.tired) flags.push('<span class="flag">😴 Нет сил</span>');
  el.flags.innerHTML = flags.join("");

  el.timeSelect.value = state.time_override;
  renderStats(state.stats, changes);
  renderWeights(state.weights, changes);
  renderLog(state.log, changes.length);
  renderMode(state);
  applyMood(state);
}

// ---------- Действия пользователя ----------
async function sendMessage(text) {
  if (busy) return;
  setBusy(true);
  const userRow = addMessage("user", text);
  showTyping();
  setSpeech("*дёргает ухом и думает…*", true);
  try {
    const data = await api("/api/chat", { message: text });
    hideTyping();

    const a = data.analysis;
    const signals = Object.entries(a.found)
      .filter(([, words]) => words.length)
      .map(([key, words]) => `${SIGNAL_NAMES[key]}: ${words.map(escapeHtml).join(", ")}`);
    addMeta(userRow, `<span>${TONE_ICONS[a.tone]} тон: ${escapeHtml(a.tone_label)}</span>` +
      (signals.length ? `<span>· ${signals.join(" · ")}</span>` : ""));

    const catRow = addMessage("cat", data.reply);
    addMeta(catRow, modeChip(data.mode, data.mode_note) + changeChips(data.changes));
    setSpeech(data.reply);
    renderState(data.state, data.changes);
    const pose = reactionFor(data.reply, a);
    if (pose) playAction(pose, REACTION_MS); // даже спящий кот «просыпается» и показывает ответ
    speak(data.reply);
  } catch (err) {
    hideTyping();
    if (err.status === 429) {          // лимит: кот сам говорит, что устал
      setSpeech(err.message);
      addMessage("system", `⏳ ${err.message}`);
    } else {
      setSpeech("*непонимающе моргает*");
      addMessage("system", `⚠️ ${err.message}`);
    }
  } finally {
    setBusy(false);
    el.input.focus();
  }
}

async function doAction(action, label) {
  if (busy) return;
  setBusy(true);
  addMessage("user", label, "action");
  playAction(action); // анимация стартует сразу, не дожидаясь сервера
  try {
    const data = await api("/api/action", { action });
    const catRow = addMessage("cat", data.reply);
    addMeta(catRow, modeChip(data.mode) + changeChips(data.changes));
    setSpeech(data.reply);
    speak(data.reply);
    renderState(data.state, data.changes);
  } catch (err) {
    addMessage("system", `⚠️ ${err.message}`);
  } finally {
    setBusy(false);
  }
}

el.form.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = el.input.value.trim();
  if (!text) return;
  el.input.value = "";
  sendMessage(text);
});

document.querySelectorAll(".action").forEach((btn) => {
  btn.addEventListener("click", () => doAction(btn.dataset.action, btn.textContent.trim()));
});

el.timeSelect.addEventListener("change", async () => {
  setBusy(true);
  try {
    const data = await api("/api/time", { period: el.timeSelect.value });
    renderState(data.state, data.changes);
  } catch (err) {
    addMessage("system", `⚠️ ${err.message}`);
  } finally {
    setBusy(false);
  }
});

el.skipBtn.addEventListener("click", async () => {
  setBusy(true);
  try {
    const data = await api("/api/skip", {});
    addMessage("system", "⏩ Прошло 2 часа (для проверки)");
    renderState(data.state, data.changes);
  } catch (err) {
    addMessage("system", `⚠️ ${err.message}`);
  } finally {
    setBusy(false);
  }
});

el.resetBtn.addEventListener("click", async () => {
  if (!confirm("Сбросить Черныша? Шкалы, веса, журнал и переписка вернутся к началу.")) return;
  setBusy(true);
  try {
    const data = await api("/api/reset", {});
    renderHistory([]);
    renderState(data.state, data.changes);
  } catch (err) {
    addMessage("system", `⚠️ ${err.message}`);
  } finally {
    setBusy(false);
  }
});

// ---------- Голос: встроенное в браузер распознавание и озвучка (Web Speech API) ----------
// Бесплатно, без ключей и без лимитов. Распознавание речи — в Chrome и Edge.
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
const INPUT_PLACEHOLDER = el.input.placeholder;
let recognizer = null;
let voiceOn = localStorage.getItem("chernysh-voice") !== "off";

function renderVoiceBtn() {
  if (!("speechSynthesis" in window)) { el.voiceBtn.hidden = true; return; }
  el.voiceBtn.textContent = voiceOn ? "🔊 Голос кота: вкл" : "🔇 Голос кота: выкл";
  el.voiceBtn.setAttribute("aria-pressed", String(voiceOn));
}

function pickVoice() {
  const ru = speechSynthesis.getVoices().filter((v) => v.lang.toLowerCase().startsWith("ru"));
  return ru.find((v) => /dmitry|pavel|дмитрий|павел/i.test(v.name)) || ru[0] || null;
}

// Кот читает вслух только слова — действия в *звёздочках* пропускаются
function speak(text) {
  if (!voiceOn || !("speechSynthesis" in window)) return;
  const clean = text.replace(/\*[^*]*\*/g, " ").replace(/\s+/g, " ").trim();
  if (!clean) return;
  speechSynthesis.cancel();
  const phrase = new SpeechSynthesisUtterance(clean);
  phrase.lang = "ru-RU";
  const voice = pickVoice();
  if (voice) phrase.voice = voice;
  phrase.pitch = 1.3; // чуть выше обычного — по-кошачьи
  phrase.rate = 1.0;
  speechSynthesis.speak(phrase);
}

el.voiceBtn.addEventListener("click", () => {
  voiceOn = !voiceOn;
  localStorage.setItem("chernysh-voice", voiceOn ? "on" : "off");
  if (!voiceOn) speechSynthesis.cancel();
  renderVoiceBtn();
});

const MIC_ERRORS = {
  "not-allowed": "Разреши доступ к микрофону: значок слева от адреса сайта → Микрофон → Разрешить.",
  "service-not-allowed": "Браузер не разрешил распознавание речи. Попробуй Chrome или Edge.",
  "no-speech": "Ничего не услышал — нажми 🎤 и скажи ещё раз.",
  "audio-capture": "Микрофон не найден.",
};
// Эти ошибки значат «служба распознавания браузера недоступна» — переходим на запись + Gemini
const BROKEN_RECOGNITION = ["network", "service-not-allowed", "language-not-supported"];
const MAX_RECORD_MS = 30000;

const AudioCtx = window.AudioContext || window.webkitAudioContext;
const canRecord = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && AudioCtx);
let recording = null; // { stream, ctx, source, processor, chunks }
let recordTimer = null;

// Режим 1 — распознавание браузера (быстро, текст виден во время речи).
// Режим 2 — запись голоса и распознавание через Gemini на нашем сервере (работает в любом браузере).
function useServerRecognition() {
  return !Recognition || localStorage.getItem("chernysh-stt") === "server";
}

function setMicState(mode) {
  el.micBtn.classList.toggle("listening", mode !== "idle");
  el.micBtn.title = mode === "recording" ? "Идёт запись — нажми ещё раз, чтобы отправить" : "Сказать голосом";
  el.input.placeholder = {
    idle: INPUT_PLACEHOLDER,
    listening: "Слушаю… говори",
    recording: "🔴 Запись… договори и нажми 🎤 ещё раз",
  }[mode];
}

function startBrowserRecognition() {
  recognizer = new Recognition();
  recognizer.lang = "ru-RU";
  recognizer.interimResults = true; // текст появляется в поле прямо во время речи
  let finalText = "";
  let switchToServer = false;
  el.input.value = "";
  setMicState("listening");

  recognizer.onresult = (event) => {
    let interim = "";
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const result = event.results[i];
      if (result.isFinal) finalText += result[0].transcript;
      else interim += result[0].transcript;
    }
    el.input.value = (finalText + interim).trim();
  };
  recognizer.onerror = (event) => {
    if (BROKEN_RECOGNITION.includes(event.error) && canRecord) {
      switchToServer = true;
      localStorage.setItem("chernysh-stt", "server"); // запомним: в этом браузере — через сервер
      return;
    }
    const message = MIC_ERRORS[event.error];
    if (message) addMessage("system", `🎤 ${message}`);
  };
  recognizer.onend = () => {
    recognizer = null;
    setMicState("idle");
    if (switchToServer) {
      addMessage("system", "🎤 Этот браузер не умеет распознавать речь сам — включил распознавание " +
        "через Gemini. Говори, идёт запись; закончишь — нажми 🎤 ещё раз.");
      startRecording();
      return;
    }
    const text = finalText.trim();
    if (text) {
      el.input.value = "";
      sendMessage(text); // сказанное уходит коту как обычное сообщение
    }
  };
  recognizer.start();
}

// Звук снимаем с микрофона напрямую «сырыми» отсчётами и сами собираем WAV.
// Так не нужно перекодировать запись браузера (WebM), а это ломалось в некоторых браузерах
// с ошибкой «Unable to decode audio data».
async function startRecording() {
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (_) {
    addMessage("system", `🎤 ${MIC_ERRORS["not-allowed"]}`);
    return;
  }
  const ctx = new AudioCtx();
  // запускаем звук; не ждём дольше секунды, чтобы кнопка никогда не «зависла»
  if (ctx.state === "suspended") await Promise.race([ctx.resume(), new Promise((r) => setTimeout(r, 1000))]);
  const source = ctx.createMediaStreamSource(stream);
  const processor = ctx.createScriptProcessor(4096, 1, 1);
  const chunks = [];
  processor.onaudioprocess = (event) => {
    chunks.push(new Float32Array(event.inputBuffer.getChannelData(0)));
  };
  source.connect(processor);
  processor.connect(ctx.destination); // без этого некоторые браузеры не присылают звук (на выходе — тишина)
  recording = { stream, ctx, source, processor, chunks };
  setMicState("recording");
  recordTimer = setTimeout(stopRecording, MAX_RECORD_MS); // не дольше 30 секунд
}

function stopRecording() {
  if (!recording) return;
  clearTimeout(recordTimer);
  const { stream, ctx, source, processor, chunks } = recording;
  recording = null;
  source.disconnect();
  processor.disconnect();
  stream.getTracks().forEach((track) => track.stop()); // выключаем микрофон
  const rate = ctx.sampleRate;
  ctx.close();
  setMicState("idle");

  const length = chunks.reduce((sum, c) => sum + c.length, 0);
  if (length === 0) {
    addMessage("system", "🎤 Микрофон не передал звук. Проверь, что выбран нужный микрофон " +
      "(значок слева от адреса сайта) и что он не выключен в Windows.");
    return;
  }
  if (length < rate * 0.4) {
    addMessage("system", "🎤 Запись получилась слишком короткой — попробуй ещё раз.");
    return;
  }
  const all = new Float32Array(length);
  let offset = 0;
  chunks.forEach((c) => { all.set(c, offset); offset += c.length; });
  transcribeAndSend(toWav(all, rate));
}

// Уменьшаем частоту до 16 кГц (для речи достаточно, файл в 3 раза меньше) и собираем WAV: моно, 16 бит
function toWav(input, inputRate) {
  const rate = 16000;
  const ratio = inputRate / rate;
  const samples = new Float32Array(Math.floor(input.length / ratio));
  for (let i = 0; i < samples.length; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = start; j < end; j++) sum += input[j];
    samples[i] = end > start ? sum / (end - start) : 0;
  }

  const view = new DataView(new ArrayBuffer(44 + samples.length * 2));
  const text = (offset, s) => { for (let i = 0; i < s.length; i++) view.setUint8(offset + i, s.charCodeAt(i)); };
  text(0, "RIFF"); view.setUint32(4, 36 + samples.length * 2, true); text(8, "WAVE");
  text(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, rate, true); view.setUint32(28, rate * 2, true); view.setUint16(32, 2, true);
  view.setUint16(34, 16, true); text(36, "data"); view.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([view], { type: "audio/wav" });
}

async function transcribeAndSend(wav) {
  let text = null;
  setBusy(true);
  el.input.placeholder = "Распознаю речь через Gemini…";
  setSpeech("*настороженно поводит ушами — прислушивается*", true);
  try {
    const res = await fetch("/api/transcribe", { method: "POST", headers: { "Content-Type": "audio/wav" }, body: wav });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Ошибка сервера (${res.status})`);
    text = (data.text || "").trim();
  } catch (err) {
    addMessage("system", `🎤 ${err.message}`);
  } finally {
    setBusy(false);
    el.input.placeholder = INPUT_PLACEHOLDER;
  }
  if (text) sendMessage(text);
  else if (text === "") addMessage("system", "🎤 Не расслышал слов — попробуй сказать ещё раз, погромче.");
}

if (!Recognition && !canRecord) {
  el.micBtn.hidden = true; // совсем старый браузер — голосового ввода нет
} else {
  el.micBtn.addEventListener("click", () => {
    if (recording) { stopRecording(); return; }          // повторное нажатие — закончить запись
    if (recognizer) { recognizer.stop(); return; }        // …или закончить распознавание
    if ("speechSynthesis" in window) speechSynthesis.cancel();
    if (useServerRecognition()) startRecording();
    else startBrowserRecognition();
  });
}
renderVoiceBtn();

// ---------- Запуск ----------
async function refresh(first = false) {
  if (busy) return;
  try {
    const data = await api("/api/state");
    if (first) renderHistory(data.state.history);
    renderState(data.state, data.changes);
  } catch (err) {
    if (first) addMessage("system", `⚠️ Не удалось связаться с сервером: ${err.message}`);
  }
}

refresh(true);
setInterval(refresh, 60_000); // раз в минуту: время суток, занятие, голод
