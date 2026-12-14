"""
Черныш («Будашка») — живой собеседник.

Сервер на FastAPI:
  * у каждого посетителя свой кот (cookie) — состояние в cats/<id>.json (шкалы, веса, журнал, чат);
  * ограничивает число сообщений в час, чтобы чужие люди не съели лимит Gemini;
  * живёт по реальному времени: сытость и бодрость снижаются, есть утро/день/вечер/ночь;
  * анализирует тон сообщений и адаптирует «веса» под поведение хозяина;
  * отвечает через Google Gemini, а без ключа или при ошибке — заготовленными фразами.

Запуск:  python main.py   (или: uvicorn main:app --reload)
"""
from __future__ import annotations

import json
import os
import random
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# 1. Настройки
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CATS_DIR = BASE_DIR / "cats"              # у каждого посетителя свой кот: cats/<id>.json
LEGACY_STATE_FILE = BASE_DIR / "state.json"  # старый «общий» кот — достанется первому посетителю

load_dotenv(BASE_DIR / ".env")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


# Посетители и защита от перерасхода Gemini (всё можно поменять в .env)
COOKIE_NAME = "chernysh_id"
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0").strip() == "1"   # на сервере с HTTPS — 1
MESSAGES_PER_HOUR = _env_int("MESSAGES_PER_HOUR", 30)        # сообщений коту в час с одного посетителя
IP_MESSAGES_PER_HOUR = _env_int("IP_MESSAGES_PER_HOUR", 60)  # с одного IP (если чистят cookie)
ACTIONS_PER_HOUR = _env_int("ACTIONS_PER_HOUR", 120)         # кнопок в час с одного посетителя
GEMINI_DAILY_LIMIT = _env_int("GEMINI_DAILY_LIMIT", 1000)    # запросов к Gemini в сутки на всех
CAT_TTL_DAYS = _env_int("CAT_TTL_DAYS", 30)                  # кот без визитов столько дней — удаляется
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
# gemini-2.5-flash больше не выдаётся новым ключам (Google отвечает 404 и советует эту модель)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite"
HISTORY_FOR_GEMINI = 10          # сколько последних реплик отправлять в Gemini

MAX_LOG = 60                     # сколько записей журнала хранить
MAX_HISTORY = 40                 # сколько реплик чата хранить

# Шкалы кота (0–100) и их начальные значения
STAT_LABELS = {"satiety": "Сытость", "energy": "Бодрость", "mood": "Настроение", "trust": "Доверие"}
INITIAL_STATS = {"satiety": 60.0, "energy": 70.0, "mood": 60.0, "trust": 50.0}

# Веса: насколько сильно действие/тон влияет на кота. Все начинаются с 1.0.
WEIGHTS = {
    "feed":     {"label": "🍗 Еда", "min": 0.4, "max": 2.0,
                 "hint": "растёт, пока кот голоден; падает, если кормят сытого"},
    "pet":      {"label": "✋ Поглаживание", "min": 0.3, "max": 1.0,
                 "hint": "падает, если гладят чаще раза в 10 мин; восстанавливается со временем"},
    "play":     {"label": "🧶 Игра", "min": 0.4, "max": 1.0,
                 "hint": "падает от слишком частых игр; восстанавливается со временем"},
    "kind":     {"label": "💬 Ласковые слова", "min": 0.5, "max": 1.0,
                 "hint": "кот привыкает к частым нежностям; восстанавливается со временем"},
    "praise":   {"label": "👏 Похвала", "min": 0.5, "max": 1.0,
                 "hint": "частая похвала приедается; восстанавливается со временем"},
    "budashka": {"label": "😻 «Будашка»", "min": 0.5, "max": 1.0,
                 "hint": "любимое прозвище слегка приедается, если звать им без перерыва"},
    "rude":     {"label": "💢 Грубость", "min": 1.0, "max": 2.0,
                 "hint": "растёт с каждой грубостью (обиды копятся), со временем забывается"},
}

# Скорости «своей жизни»
SATIETY_DECAY_PER_HOUR = 6.0     # сытость падает на 6 в час
ENERGY_DECAY_PER_HOUR = 4.0      # бодрость падает на 4 в час
HUNGRY_MOOD_DROP_PER_HOUR = 3.0  # если сытость < 20, настроение падает на 3 в час
WEIGHT_RECOVERY_PER_HOUR = 0.1   # веса возвращаются к 1.0 со скоростью 0.1 в час
FEED_GROWTH_PER_HOUR = 0.1       # пока кот голоден (<30), вес еды растёт на 0.1 в час
TIME_STEP_SECONDS = 600          # время учитывается шагами не короче 10 минут
MAX_ELAPSED_HOURS = 72           # больше 3 суток разом не считаем
HABIT_WINDOW_SECONDS = 600       # «слишком часто» = повтор раньше чем через 10 минут

# ---------------------------------------------------------------------------
# 2. Время суток и занятия кота
# ---------------------------------------------------------------------------
PERIODS = {
    "morning": {"label": "Утро", "icon": "🌅"},   # 6:00–11:00
    "day":     {"label": "День", "icon": "☀️"},    # 11:00–18:00
    "evening": {"label": "Вечер", "icon": "🌆"},  # 18:00–23:00
    "night":   {"label": "Ночь", "icon": "🌙"},    # 23:00–6:00
}

ACTIVITIES = {
    "morning": ["сидит у миски и выразительно смотрит на тебя",
                "ходит за тобой хвостиком и требовательно мяукает",
                "сидит на твоей подушке и ждёт завтрака"],
    "morning_fed": ["умывается после завтрака",
                    "довольно щурится на подоконнике",
                    "дремлет у тебя на коленях"],
    "day": ["спит на подоконнике на своей подушке",
            "спит на батарее",
            "дремлет на подоконнике в солнечном пятне",
            "лежит в коробке и делает вид, что его нет",
            "спит, свернувшись бубликом в кресле"],
    "evening": ["охотится на тапок",
                "караулит муху у окна",
                "гоняет фантик по коридору",
                "сидит в засаде за шторой"],
    "night_active": ["носится по дому как угорелый",
                     "роняет ручку со стола — просто потому что может",
                     "устроил ночной забег по коридору"],
    "night_sleep": ["спит на подоконнике на своей подушке",
                    "спит у тебя в ногах",
                    "спит, накрыв нос хвостом"],
    "tired": ["лежит пластом и экономит силы",
              "дремлет, лениво приоткрыв один глаз"],
}


def current_period(state: dict, now: float) -> str:
    """Время суток: ручной режим (для проверки) или реальные часы компьютера."""
    override = state.get("time_override", "auto")
    if override in PERIODS:
        return override
    hour = datetime.fromtimestamp(now).hour
    if 6 <= hour < 11:
        return "morning"
    if 11 <= hour < 18:
        return "day"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def current_activity(state: dict, now: float) -> str:
    """Чем кот занят прямо сейчас. Меняется раз в 20 минут, зависит от состояния."""
    s = state["stats"]
    period = current_period(state, now)
    if state.get("offended", 0) > 0:
        return "сидит к тебе спиной — обиделся"
    if s["satiety"] < 20:
        return "сидит у пустой миски и смотрит с укором"
    if period == "night":
        key = "night_active" if s["energy"] >= 40 else "night_sleep"
    elif s["energy"] < 15 and period != "morning":
        key = "tired"
    elif period == "morning" and s["satiety"] >= 70:
        key = "morning_fed"  # утром, но уже позавтракал — не «требует еды»
    else:
        key = period
    bucket = int(now // 1200)  # одно занятие на 20 минут, чтобы не прыгало при обновлении
    return random.Random(f"{key}-{bucket}").choice(ACTIVITIES[key])


def is_morning_ritual(state: dict, now: float) -> bool:
    """Утренняя фишка: утро + кот голоден (сытость ниже 70) + не обижен."""
    return (current_period(state, now) == "morning" and state["stats"]["satiety"] < 70
            and state.get("offended", 0) == 0)


# ---------------------------------------------------------------------------
# 3. Хранение состояния: у каждого посетителя свой файл cats/<id>.json
# ---------------------------------------------------------------------------
VISITOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")   # только такие id — никаких «../» в пути
_locks_guard = threading.Lock()
_visitor_locks: dict[str, threading.Lock] = {}


def visitor_lock(vid: str) -> threading.Lock:
    """Свой замок на каждого кота: пока Gemini думает над ответом одному гостю, другие не ждут."""
    with _locks_guard:
        if len(_visitor_locks) > 5000:   # не копим замки бесконечно
            for key in [k for k, lock in _visitor_locks.items() if not lock.locked()]:
                del _visitor_locks[key]
        return _visitor_locks.setdefault(vid, threading.Lock())


def state_path(vid: str) -> Path:
    return CATS_DIR / f"{vid}.json"


def cat_exists(vid: str) -> bool:
    return state_path(vid).exists()


_last_cleanup = 0.0


def cleanup_old_cats(now: float) -> None:
    """Раз в час удаляем котов, которых не навещали CAT_TTL_DAYS дней, — чтобы диск не забивался."""
    global _last_cleanup
    if now - _last_cleanup < 3600:
        return
    _last_cleanup = now
    limit = now - CAT_TTL_DAYS * 86400
    for path in CATS_DIR.glob("*.json"):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
        except OSError:
            pass


def new_state(now: float) -> dict:
    return {
        "version": 1,
        "stats": dict(INITIAL_STATS),
        "weights": {key: 1.0 for key in WEIGHTS},
        "last_update": now,      # когда последний раз учитывали прошедшее время
        "last_used": {},         # когда последний раз было действие/сигнал (для привыкания)
        "offended": 0,           # сколько ещё сообщений кот будет дуться
        "time_override": "auto",
        "log": [],
        "history": [],
        "last_mode": None,
        "last_mode_note": "",
    }


def load_state(vid: str, now: float) -> dict:
    path = state_path(vid)
    if not path.exists():
        return new_state(now)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        base = new_state(now)
        for key, value in base.items():          # дополняем недостающие поля
            data.setdefault(key, value)
        for key, value in base["stats"].items():
            data["stats"].setdefault(key, value)
        for key, value in base["weights"].items():
            data["weights"].setdefault(key, value)
        return data
    except (json.JSONDecodeError, OSError, AttributeError, TypeError):
        state = new_state(now)
        add_event(state, now, "⚠️ Файл состояния был повреждён — Черныш начал с начальных значений", [])
        return state


def save_state(vid: str, state: dict) -> None:
    CATS_DIR.mkdir(exist_ok=True)
    path = state_path(vid)
    text = json.dumps(state, ensure_ascii=False, indent=2)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    # Атомарная замена: файл не испортится при сбое. На Windows замена может быть
    # ненадолго запрещена, если файл в этот момент читает редактор или антивирус —
    # тогда пробуем ещё несколько раз, а в крайнем случае пишем напрямую.
    for _ in range(10):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            time.sleep(0.05)
    else:
        path.write_text(text, encoding="utf-8")
        tmp.unlink(missing_ok=True)
    cleanup_old_cats(time.time())


def adopt_legacy_cat(vid: str) -> None:
    """Если остался старый общий state.json (версия «один кот на всех») — он достаётся
    первому посетителю, чтобы хозяин не потерял своего кота после обновления."""
    if LEGACY_STATE_FILE.exists() and not cat_exists(vid):
        CATS_DIR.mkdir(exist_ok=True)
        try:
            os.replace(LEGACY_STATE_FILE, state_path(vid))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 4. Изменение параметров с записью в журнал «Что изменилось»
# ---------------------------------------------------------------------------
def _clock(now: float) -> str:
    return datetime.fromtimestamp(now).strftime("%H:%M")


def _push_log(state: dict, entry: dict, changes: list) -> None:
    state["log"].append(entry)
    del state["log"][:-MAX_LOG]
    changes.append(entry)


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def change_stat(state: dict, now: float, key: str, delta: float, reason: str, changes: list) -> float:
    old = state["stats"][key]
    new = clamp(old + delta)
    state["stats"][key] = round(new, 2)
    real = new - old
    if abs(real) >= 0.05:
        _push_log(state, {"time": _clock(now), "type": "stat", "key": key, "label": STAT_LABELS[key],
                          "delta": round(real, 1), "value": round(new), "reason": reason}, changes)
    return real


def set_weight(state: dict, now: float, key: str, new: float, reason: str, changes: list) -> None:
    info = WEIGHTS[key]
    old = state["weights"][key]
    new = round(clamp(new, info["min"], info["max"]), 3)
    state["weights"][key] = new
    if abs(new - old) >= 0.005:
        _push_log(state, {"time": _clock(now), "type": "weight", "key": key, "label": info["label"],
                          "old": round(old, 2), "value": round(new, 2), "delta": round(new - old, 2),
                          "reason": reason}, changes)


def add_event(state: dict, now: float, text: str, changes: list) -> None:
    _push_log(state, {"time": _clock(now), "type": "event", "reason": text}, changes)


def habituate(state: dict, now: float, key: str, step: float, reason: str, changes: list) -> None:
    """Привыкание: если то же самое было меньше 10 минут назад — вес снижается."""
    last = state["last_used"].get(key)
    if last is not None and now - last < HABIT_WINDOW_SECONDS:
        set_weight(state, now, key, state["weights"][key] - step, reason, changes)
    state["last_used"][key] = now


def _towards(value: float, target: float, step: float) -> float:
    if value < target:
        return min(target, value + step)
    return max(target, value - step)


def _fmt_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} ч {minutes} мин"
    if hours:
        return f"{hours} ч"
    return f"{minutes} мин"


def process_time(state: dict, now: float, changes: list) -> None:
    """«Своя жизнь»: учитываем реальное время, прошедшее с прошлого раза."""
    elapsed = now - state["last_update"]
    if elapsed < TIME_STEP_SECONDS:
        return
    state["last_update"] = now
    hours = min(elapsed / 3600, MAX_ELAPSED_HOURS)
    passed = f"прошло {_fmt_duration(elapsed)}"

    change_stat(state, now, "satiety", -SATIETY_DECAY_PER_HOUR * hours, f"{passed} — проголодался", changes)
    change_stat(state, now, "energy", -ENERGY_DECAY_PER_HOUR * hours, f"{passed} — устал", changes)
    if state["stats"]["satiety"] < 20:
        change_stat(state, now, "mood", -HUNGRY_MOOD_DROP_PER_HOUR * hours,
                    "голодный кот — грустный кот", changes)

    step = WEIGHT_RECOVERY_PER_HOUR * hours
    for key in ("pet", "play", "kind", "praise", "budashka"):
        if state["weights"][key] < 1.0:
            set_weight(state, now, key, _towards(state["weights"][key], 1.0, step),
                       f"{passed} — соскучился, снова радует сильнее", changes)
    if state["weights"]["rude"] > 1.0:
        set_weight(state, now, "rude", _towards(state["weights"]["rude"], 1.0, step),
                   f"{passed} — обиды забываются", changes)

    feed = state["weights"]["feed"]
    if state["stats"]["satiety"] < 30:
        set_weight(state, now, "feed", feed + FEED_GROWTH_PER_HOUR * hours,
                   "давно не кормили — еда ценится сильнее", changes)
    elif feed != 1.0:
        set_weight(state, now, "feed", _towards(feed, 1.0, step),
                   f"{passed} — ценность еды возвращается к обычной", changes)

    if state.get("offended", 0) > 0 and hours >= 1:
        state["offended"] = 0
        add_event(state, now, "😌 Прошло время — Черныш остыл и больше не дуется", changes)


# ---------------------------------------------------------------------------
# 5. Анализ тона сообщения (без учёта регистра, по корню слова)
# ---------------------------------------------------------------------------
# Слово считается сигналом, если НАЧИНАЕТСЯ с одного из корней («будаш» → Будашка, будашечка, Будаш).
# Буква «ё» заменяется на «е», поэтому корни записаны через «е».
SIGNAL_STEMS = {
    "budashka": ["будаш"],
    "rude": ["дурак", "дура", "дурн", "тупой", "тупая", "тупиц", "глуп", "заткн", "отстан", "отвал",
             "уйди", "бесиш", "бесит", "надоел", "вонюч", "урод", "идиот", "гадк", "гадин", "скотин",
             "противн", "плохой", "плохая", "ненавиж", "мерзк", "дебил", "балбес"],
    "praise": ["молодец", "молодчин", "умниц", "умнич", "умный", "хорош", "красав", "красив", "лучш",
               "прекрас", "замечат", "классн", "супер", "чудесн"],
    "kind": ["котик", "котей", "котен", "кис", "милый", "милая", "милаш", "любл", "любим", "ласк",
             "солныш", "зайк", "малыш", "пушист", "обним", "целу", "родн", "сладк", "мурлык",
             "извин", "прости"],
    "food": ["еда", "еды", "еду", "едой", "корм", "покорм", "куша", "поешь", "мяс", "рыб", "вкусн",
             "сосис", "колбас", "молок", "завтрак", "обед", "ужин", "голод", "миск", "вкусняш"],
}
EXACT_WORDS = {"rude": {"фу", "брысь"}}  # короткие слова — только целиком
RUDE_PHRASES = ["пошел вон", "иди отсюда", "вон отсюда", "уйди отсюда"]
NEGATIONS = {"не", "ни"}
WORD_RE = re.compile(r"[a-zа-я]+")
TONE_LABELS = {"kind": "ласковый", "neutral": "нейтральный", "rude": "грубый"}


def analyze_message(text: str) -> dict:
    norm = text.lower().replace("ё", "е")
    words = WORD_RE.findall(norm)
    found: dict[str, list[str]] = {key: [] for key in SIGNAL_STEMS}

    for i, word in enumerate(words):
        prev = words[i - 1] if i > 0 else ""
        for signal, stems in SIGNAL_STEMS.items():
            if word in EXACT_WORDS.get(signal, ()) or any(word.startswith(stem) for stem in stems):
                if prev in NEGATIONS and signal in ("kind", "praise"):
                    found["rude"].append(f"не {word}")    # «не люблю», «не молодец»
                elif prev in NEGATIONS and signal == "rude":
                    pass                                   # «не дурак» — это не грубость
                else:
                    found[signal].append(word)
                break

    for phrase in RUDE_PHRASES:
        if phrase in norm:
            found["rude"].append(phrase)

    positive = len(found["kind"]) + len(found["praise"]) + len(found["budashka"])
    if found["rude"] and len(found["rude"]) >= positive:
        tone = "rude"
    elif positive:
        tone = "kind"
    else:
        tone = "neutral"
    return {"tone": tone, "tone_label": TONE_LABELS[tone], "found": found}


MESSAGE_EFFECTS = {
    "budashka": {"mood": 7, "trust": 3, "reason": "назвали «Будашкой» — любимое прозвище",
                 "habit": "«Будашка» звучит слишком часто — радует чуть меньше"},
    "kind": {"mood": 4, "trust": 3, "reason": "ласковые слова",
             "habit": "нежностей очень много — кот привыкает"},
    "praise": {"mood": 5, "trust": 2, "reason": "похвалили",
               "habit": "хвалят слишком часто — похвала приедается"},
}


def apply_message(state: dict, analysis: dict, now: float, changes: list) -> None:
    found = analysis["found"]
    if analysis["tone"] == "rude":
        w = state["weights"]["rude"]
        words = ", ".join(f"«{x}»" for x in found["rude"][:3])
        change_stat(state, now, "mood", -10 * w, f"грубость: {words} (вес {w:.2f})", changes)
        change_stat(state, now, "trust", -8 * w, f"грубость: {words} (вес {w:.2f})", changes)
        set_weight(state, now, "rude", w + 0.15, "обиды копятся — следующая грубость ранит сильнее", changes)
        state["offended"] = 2
        add_event(state, now, "😾 Черныш обиделся — пару сообщений будет отвечать коротко", changes)
        return

    for signal in ("budashka", "kind", "praise"):
        if found[signal]:
            eff = MESSAGE_EFFECTS[signal]
            w = state["weights"][signal]
            change_stat(state, now, "mood", eff["mood"] * w, f"{eff['reason']} (вес {w:.2f})", changes)
            change_stat(state, now, "trust", eff["trust"] * w, f"{eff['reason']} (вес {w:.2f})", changes)
            habituate(state, now, signal, 0.05, eff["habit"], changes)

    if analysis["tone"] == "kind" and state["offended"] > 0 and state["stats"]["trust"] >= 30:
        state["offended"] = 0
        add_event(state, now, "💛 Ласковое слово — Черныш простил обиду", changes)
    elif analysis["tone"] == "neutral":
        change_stat(state, now, "trust", 1, "просто поговорили — привыкает к голосу хозяина", changes)


# ---------------------------------------------------------------------------
# 6. Действия: покормить, погладить, поиграть
# ---------------------------------------------------------------------------
def do_feed(state: dict, now: float, changes: list) -> str:
    s, w = state["stats"], state["weights"]["feed"]
    state["last_used"]["feed"] = now
    if s["satiety"] >= 85:
        change_stat(state, now, "satiety", 3, "уже сыт — поел из вежливости", changes)
        set_weight(state, now, "feed", w - 0.2, "кормят, когда кот сыт — еда приелась", changes)
        return "feed_full"
    change_stat(state, now, "satiety", 30 * w, f"покормили (вес еды {w:.2f})", changes)
    change_stat(state, now, "mood", 6 * w, f"вкусно! (вес еды {w:.2f})", changes)
    change_stat(state, now, "trust", 3 * w, "хозяин кормит — значит, хороший", changes)
    change_stat(state, now, "energy", 5, "поел — прибавилось сил", changes)
    if w > 1.0:
        set_weight(state, now, "feed", 1 + (w - 1) / 2, "наелся — еда снова ценится почти как обычно", changes)
    return "feed_long" if w >= 1.3 else "feed"


def do_pet(state: dict, now: float, changes: list) -> str:
    s, w = state["stats"], state["weights"]["pet"]
    if s["trust"] < 25:
        change_stat(state, now, "mood", 2 * w, "погладили, но кот насторожен (доверие низкое)", changes)
        change_stat(state, now, "trust", 3 * w, "осторожно привыкает к рукам", changes)
        key = "pet_low_trust"
    else:
        hungry = s["satiety"] < 25
        k = 0.5 if hungry else 1.0
        note = " — но голодному не до ласки, эффект ×0.5" if hungry else ""
        change_stat(state, now, "mood", 8 * w * k, f"погладили (вес {w:.2f}){note}", changes)
        change_stat(state, now, "trust", 4 * w * k, f"погладили (вес {w:.2f}){note}", changes)
        key = "pet_hungry" if hungry else "pet"
        if state["offended"] > 0:
            state["offended"] = 0
            add_event(state, now, "✋ Погладили — Черныш простил обиду", changes)
            key = "pet_forgive"
    habituate(state, now, "pet", 0.1, "гладят слишком часто — кот привыкает, радует меньше", changes)
    return key


def do_play(state: dict, now: float, changes: list) -> str:
    s, w = state["stats"], state["weights"]["play"]
    if s["energy"] < 15:
        change_stat(state, now, "mood", -3, "нет сил играть, а пристают", changes)
        return "play_tired"
    evening = current_period(state, now) == "evening"
    bonus = 1.5 if evening else 1.0
    note = ", вечер ×1.5 — время охоты" if evening else ""
    change_stat(state, now, "mood", 10 * w * bonus, f"поиграли (вес {w:.2f}{note})", changes)
    change_stat(state, now, "trust", 2 * w, "играем вместе", changes)
    change_stat(state, now, "energy", -12, "набегался", changes)
    change_stat(state, now, "satiety", -5, "проголодался от беготни", changes)
    habituate(state, now, "play", 0.1, "играют слишком часто — надоедает", changes)
    return "play_evening" if evening else "play"


ACTIONS = {
    "feed": (do_feed, "🍗 *покормил Черныша*"),
    "pet": (do_pet, "✋ *погладил Черныша*"),
    "play": (do_play, "🧶 *поиграл с Чернышом*"),
}

# ---------------------------------------------------------------------------
# 7. Офлайн-фразы (работают без ключа и при недоступности Gemini)
# ---------------------------------------------------------------------------
OFFLINE = {
    "morning_ritual": [
        "*мнёт лапками* *мурчит в ухо* *бодается* Мрр… Это всё прекрасно, но где мой завтрак?",
        "*мнёт тебе живот лапками* Массаж оплачивается едой. *мурчит в ухо* *бодается лбом*",
        "*бодается* *мурчит прямо в ухо* *мнёт лапками одеяло* Слова слышу. Звука открывающегося корма — нет.",
        "*мнёт лапками* *мурчит в ухо* Утро без завтрака — философская ошибка. *бодается*",
        "*бодается* *мнёт лапками* *мурчит в ухо* Да-да, я тебя тоже. А теперь — к миске!",
    ],
    "offended": ["*отворачивается*", "Фыр.", "*уходит под диван*", "Не разговариваю.", "*дёргает хвостом* Ясно."],
    "sulking": ["*сидит спиной* Я всё ещё обижен.", "Хм. *косится и молчит*",
                "*молча вылизывает лапу*", "Посмотрим на твоё поведение."],
    "hungry": ["*смотрит на миску, потом на тебя, потом снова на миску* Намёк понятен?",
               "Мяу. Это было «я умираю от голода» на кошачьем.",
               "*громко топает к кухне* Разговоры потом. Сначала еда.",
               "Я бы ответил развёрнуто, но голодный философ — плохой философ."],
    "budashka": ["*глаза-блюдца* Будашка? Это я! *мурчит и трётся о ноги*",
                 "Мрр, «Будашка»… Повтори ещё раз, мне нравится. *бодается*",
                 "*подбегает, задрав хвост трубой* Будашка на связи!",
                 "*жмурится от удовольствия* Так меня зовут только хорошие люди."],
    "kind": ["*мурчит* Ну ладно, ладно, ты тоже ничего.",
             "*трётся щекой о руку* Мрр. Продолжай, я разрешаю.",
             "*медленно моргает* Это кошачий поцелуй. Цени.",
             "*урчит как маленький трактор* Приятно, когда тебя ценят."],
    "low_trust": ["*настороженно смотрит издалека* Мяу… посмотрим.",
                  "*держится на расстоянии* Слова хорошие. Но я ещё подумаю."],
    "tired": ["*зевает во всю пасть* Сил нет даже мяукнуть.",
              "*лежит пластом* Я в режиме энергосбережения."],
    "food_talk": ["Ты сказал «еда»? *уши торчком* Я слушаю очень внимательно.",
                  "*облизывается* Продолжай, тема мне близка.",
                  "Еда — это единственная тема, достойная философа. *садится поближе*"],
    "day": ["*зевает* Мрр… Днём я думаю о вечном. В основном — с закрытыми глазами.",
            "*приоткрывает один глаз* А, это ты. Я тут сплю, вообще-то.",
            "*потягивается и снова сворачивается* Поговорим, когда солнце сдвинется.",
            "Мяу… *лениво дёргает хвостом* День создан для сна."],
    "evening": ["*прижимается к полу и виляет попой* Я на охоте, не спугни!",
                "*глаза горят* Вечер! Время ловить всё, что шевелится.",
                "*выпрыгивает из-за шторы* Ага! Попался! …А, это ты.",
                "*носится за фантиком* Некогда, у меня важная операция."],
    "night_active": ["*с топотом проносится мимо* Ночь — лучшее время для забега!",
                     "*роняет что-то со стола* Это не я. Это гравитация.",
                     "*тыгыдык-тыгыдык* Почему ты не спишь? А, я тебя разбудил."],
    "night_sleep": ["*сонно мурчит* Мрр… ночь же. Спи.",
                    "*не открывая глаз* Мяу. Утром поговорим. И покормишь."],
}

ACTION_REPLIES = {
    "feed": ["*хрум-хрум* Мрр… Вот это я понимаю — разговор по делу.",
             "*ест, урча* Ты лучший человек в этом доме. Пока что.",
             "*вылизывает миску* Принято. Можешь продолжать меня любить."],
    "feed_long": ["*набрасывается на еду* Наконец-то! Я уже начал писать завещание.",
                  "*ест так, будто неделю не ел* Мрр! Ценю, ценю каждую крошку!"],
    "feed_full": ["*нюхает и отворачивается* Я сыт. Но спасибо за заботу.",
                  "*лениво откусывает кусочек* Из вежливости. Больше не надо."],
    "pet": ["*мурчит и выгибает спину* Да, вот тут. И за ушком.",
            "*жмурится* Мрр… Можешь продолжать ещё минут сорок.",
            "*подставляет щёку* Правильные руки."],
    "pet_hungry": ["*мурчит, но смотрит на кухню* Приятно. Но лучше бы покормил.",
                   "*терпит ласку* Гладить — хорошо. Кормить — лучше."],
    "pet_low_trust": ["*вздрагивает, но не убегает* …Ладно. Только осторожно.",
                      "*прижимает уши* Я тебя запомнил. Посмотрим."],
    "pet_forgive": ["*сначала дуется, потом мурчит* Ну… ладно. Прощаю. Но я всё помню.",
                    "*бодается в руку* Хорошо, мир. Но с тебя вкусняшка."],
    "play": ["*прыгает на верёвочку* Попалась! *грызёт*",
             "*гоняется за игрушкой* Я грозный хищник! Ну, почти.",
             "*кувыркается* Ещё! Ещё раз!"],
    "play_evening": ["*охотничий прыжок* Вечерняя охота — моя стихия! Мрр!",
                     "*глаза горят, хвост трубой* Вот ЭТО я понимаю — вечер!"],
    "play_tired": ["*даже не поднимает голову* Нет сил. Играй сам.",
                   "*вяло шевелит лапой* Это была игра. Я устал."],
}


def _pick(options: list[str], last: str) -> str:
    choices = [x for x in options if x != last] or options
    return random.choice(choices)


def _last_cat_text(state: dict) -> str:
    for item in reversed(state["history"]):
        if item["role"] == "cat":
            return item["text"]
    return ""


def offline_chat_reply(state: dict, now: float, analysis: dict, ritual: bool) -> str:
    s, found, tone = state["stats"], analysis["found"], analysis["tone"]
    if tone == "rude":
        key = "offended"
    elif state["offended"] > 0:
        key = "sulking"
    elif ritual:
        key = "morning_ritual"
    elif s["satiety"] < 25:
        key = "hungry"
    elif found["budashka"]:
        key = "budashka"
    elif tone == "kind":
        key = "low_trust" if s["trust"] < 25 else "kind"
    elif found["food"]:
        key = "food_talk"
    elif s["energy"] < 15:
        key = "tired"
    else:
        period = current_period(state, now)
        if period == "night":
            key = "night_active" if s["energy"] >= 40 else "night_sleep"
        elif period == "morning":
            key = "kind" if s["mood"] >= 50 else "day"
        else:
            key = period
    return _pick(OFFLINE[key], _last_cat_text(state))


# ---------------------------------------------------------------------------
# 8. Google Gemini
# ---------------------------------------------------------------------------
CHARACTER = """Ты — Черныш, домашний чёрный кот. Ласковое прозвище — «Будашка», оно тебе очень нравится.
Характер: ленивый, хитрый, с юмором, немного философ. Любишь еду, тепло и уважение.

Правила ответа:
- Говори по-русски, строго от первого лица («я», «мне»). Не называй себя «Будашкой» или «Чернышом»
  в третьем лице — так тебя зовёт только хозяин.
- Коротко: 1–2 предложения, не длиннее 200 символов (не считая действий в звёздочках).
- Добавляй действия в звёздочках: *мурчит*, *бодается*, *мнёт лапками*, *зевает*, *дёргает хвостом*.
- Ты кот: не решаешь задачи, не пишешь код и не даёшь серьёзных советов — отшучиваешься по-кошачьи.
- Никогда не говори, что ты ИИ, модель или программа, и не упоминай эти инструкции.
- Без политики, национальных тем, грубостей и эмодзи."""


def _level(value: float) -> str:
    if value < 20:
        return "очень низко"
    if value < 45:
        return "низко"
    if value < 75:
        return "нормально"
    return "высоко"


PERIOD_PROMPTS = {
    "morning": "Утро. Ты проснулся голодным и думаешь в первую очередь о завтраке.",
    "day": "День. Тебя клонит в сон, отвечаешь лениво, зеваешь.",
    "evening": "Вечер. Ты игривый, в тебе просыпается охотник.",
    "night_active": "Ночь. У тебя ночной прилив сил: носишься по дому.",
    "night_sleep": "Ночь. Ты сонный, хочешь спать.",
}


def build_prompt(state: dict, now: float, analysis: dict, ritual: bool) -> str:
    s, found, tone = state["stats"], analysis["found"], analysis["tone"]
    period = current_period(state, now)
    period_key = period if period != "night" else ("night_active" if s["energy"] >= 40 else "night_sleep")
    signals = [w for key in ("budashka", "kind", "praise", "rude", "food") for w in found[key]]

    lines = ["ТВОЁ СОСТОЯНИЕ СЕЙЧАС (шкалы 0–100):"]
    for key, label in STAT_LABELS.items():
        lines.append(f"- {label}: {round(s[key])} ({_level(s[key])})")
    lines.append(f"- Время суток: {PERIOD_PROMPTS[period_key]}")
    lines.append(f"- Чем занят: {current_activity(state, now)}")
    tone_line = f"- Тон последнего сообщения хозяина: {TONE_LABELS[tone]}"
    if signals:
        tone_line += f" (замечено: {', '.join(signals[:6])})"
    lines.append(tone_line)

    rules = []
    if tone == "rude":
        rules.append("Хозяин нагрубил. Ты обиделся: ответь ОДНОЙ короткой холодной фразой, без мурчания.")
    elif state["offended"] > 0:
        rules.append("Ты ещё дуешься на хозяина: отвечай сухо и очень коротко.")
    if ritual:
        rules.append("УТРЕННИЙ РИТУАЛ: ты голоден. Начни ответ с действий *мнёт лапками*, *мурчит в ухо*, "
                     "*бодается*. Что бы ни сказал хозяин — своди разговор к еде и требуй завтрак.")
    elif s["satiety"] < 25 and tone != "rude":
        rules.append("Ты очень голоден: постоянно намекай на еду.")
    if found["budashka"] and tone != "rude":
        rules.append("Тебя назвали «Будашкой» — любимым прозвищем! Покажи радость.")
    if tone == "kind" and state["offended"] == 0:
        rules.append("Хозяин ласков — отвечай теплее, можно помурчать.")
    if s["trust"] < 25:
        rules.append("Доверие к хозяину низкое: держись настороженно.")
    elif s["trust"] >= 75:
        rules.append("Ты очень доверяешь хозяину: можешь быть нежным.")
    if s["energy"] < 20:
        rules.append("Сил почти нет: отвечай вяло, зевай.")
    if s["mood"] < 25:
        rules.append("Настроение плохое: ворчи.")
    if rules:
        lines.append("")
        lines.append("КАК ОТВЕЧАТЬ СЕЙЧАС:")
        lines.extend(f"- {r}" for r in rules)

    lines.append("")
    lines.append(f"ПОСЛЕДНИЕ РЕПЛИКИ (не больше {HISTORY_FOR_GEMINI}):")
    for item in state["history"][-HISTORY_FOR_GEMINI:]:
        who = "Хозяин" if item["role"] == "user" else "Черныш"
        lines.append(f"{who}: {item['text']}")
    lines.append("")
    lines.append("Ответь на последнюю реплику хозяина как Черныш.")
    return "\n".join(lines)


_gemini_client = None
_gemini_day = {"date": "", "count": 0}
_gemini_day_lock = threading.Lock()


def _gemini_quota_ok() -> bool:
    """Общий предел запросов к Gemini в сутки — чтобы чужие люди не съели лимит ключа."""
    today = datetime.now().strftime("%Y-%m-%d")
    with _gemini_day_lock:
        if _gemini_day["date"] != today:
            _gemini_day.update(date=today, count=0)
        if _gemini_day["count"] >= GEMINI_DAILY_LIMIT:
            return False
        _gemini_day["count"] += 1
        return True


def _call_gemini(contents, config_kwargs: dict, empty_ok: bool = False) -> tuple[str | None, str]:
    """Общий вызов Gemini. Возвращает (текст, причина_ошибки); текст None — значит, не получилось."""
    global _gemini_client
    if not GEMINI_API_KEY:
        return None, "ключ GEMINI_API_KEY не задан в .env"
    if not _gemini_quota_ok():
        return None, "на сегодня исчерпан дневной лимит ответов через Gemini"
    for attempt in (1, 2):  # при разовом сбое связи — одна повторная попытка
        try:
            from google import genai
            from google.genai import types

            if _gemini_client is None:
                _gemini_client = genai.Client(api_key=GEMINI_API_KEY,
                                              http_options=types.HttpOptions(timeout=30_000))
            if callable(contents):           # части запроса, которым нужен модуль types (аудио)
                contents = contents(types)
            response = _gemini_client.models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            text = (response.text or "").strip()
            if not text and not empty_ok:
                return None, "Gemini вернул пустой ответ"
            return text, ""
        except Exception as exc:  # сеть, лимиты, неверный ключ — всё уводим в запасной режим
            message = str(exc)
            print(f"[Gemini] ошибка (попытка {attempt}): {type(exc).__name__}: {message[:200]}")
            # Эти ошибки повтором не исправить
            if "429" in message or "RESOURCE_EXHAUSTED" in message:
                return None, "исчерпан бесплатный лимит Gemini"
            if "API_KEY" in message.upper() or "403" in message or "401" in message:
                return None, "ключ Gemini не подошёл"
            if "404" in message or "NOT_FOUND" in message:
                return None, f"модель {GEMINI_MODEL} недоступна для этого ключа (см. GEMINI_MODEL в .env)"
            if attempt == 1:
                time.sleep(0.5)
    return None, "Gemini недоступен"


def ask_gemini(prompt: str) -> tuple[str | None, str]:
    """Ответ кота. Если текст None — нужен офлайн-режим."""
    text, error = _call_gemini(prompt, {
        "system_instruction": CHARACTER,
        "temperature": 0.9,
        "max_output_tokens": 1024,  # с запасом: ответ кота короткий, но модель может «подумать»
    })
    return (text[:700] if text else None), error


TRANSCRIBE_PROMPT = ("Это запись голоса человека, который разговаривает со своим котом. "
                     "Распознай речь (обычно на русском) и верни ТОЛЬКО распознанный текст — "
                     "без кавычек, пояснений и описаний звуков. Если речи не слышно, верни пустой ответ.")


def transcribe_audio(data: bytes, mime: str) -> tuple[str | None, str]:
    """Запасной голосовой ввод: Gemini переводит запись в текст."""
    text, error = _call_gemini(
        lambda types: [types.Part.from_bytes(data=data, mime_type=mime), TRANSCRIBE_PROMPT],
        {"temperature": 0.0, "max_output_tokens": 512},
        empty_ok=True,
    )
    if text is None:
        return None, error
    return text.strip().strip('"«»').strip()[:500], ""


def make_chat_reply(state: dict, now: float, analysis: dict, ritual: bool) -> tuple[str, str, str]:
    text, error = ask_gemini(build_prompt(state, now, analysis, ritual))
    if text:
        if ritual:
            low = text.lower()
            # Гарантируем ритуал: дописываем только те действия, которых модель не упомянула
            missing = []
            if "мн" not in low:
                missing.append("мнёт лапками")
            if "мур" not in low and "мрр" not in low:
                missing.append("мурчит в ухо")
            if "бода" not in low:
                missing.append("бодается")
            if missing:
                text = f"*{', '.join(missing)}* " + text
        return text, "gemini", ""
    return offline_chat_reply(state, now, analysis, ritual), "offline", error


# ---------------------------------------------------------------------------
# 9. Что отдаём на страницу
# ---------------------------------------------------------------------------
def add_history(state: dict, role: str, text: str, now: float, kind: str = "chat") -> None:
    state["history"].append({"role": role, "text": text, "time": _clock(now), "kind": kind})
    del state["history"][:-MAX_HISTORY]


def public_state(state: dict, now: float) -> dict:
    s = state["stats"]
    period = current_period(state, now)
    return {
        "stats": {key: {"label": label, "value": round(s[key])} for key, label in STAT_LABELS.items()},
        "weights": [{"key": key, "label": info["label"], "value": round(state["weights"][key], 2),
                     "min": info["min"], "max": info["max"], "hint": info["hint"]}
                    for key, info in WEIGHTS.items()],
        "period": {"key": period, **PERIODS[period]},
        "time_override": state.get("time_override", "auto"),
        "clock": _clock(now),
        "activity": current_activity(state, now),
        "flags": {
            "ritual": is_morning_ritual(state, now),
            "offended": state.get("offended", 0) > 0,
            "hungry": s["satiety"] < 25,
            "tired": s["energy"] < 15,
        },
        "log": state["log"][-40:],
        "history": state["history"][-MAX_HISTORY:],
        "gemini_configured": bool(GEMINI_API_KEY),
        "last_mode": state.get("last_mode"),
        "last_mode_note": state.get("last_mode_note", ""),
    }


# ---------------------------------------------------------------------------
# 10. Адреса сервера (API)
# ---------------------------------------------------------------------------
app = FastAPI(title="Черныш — живой собеседник")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def always_fresh_page(request: Request, call_next):
    """Браузер всегда сверяет страницу, стили и скрипт с сервером —
    после обновления кода не нужно жать Ctrl+F5 (неизменённые файлы всё равно не перекачиваются)."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def visitor(request: Request, response: Response) -> str:
    """Кто пришёл: id посетителя из cookie. Новому гостю — новый id и, значит, свой кот."""
    vid = request.cookies.get(COOKIE_NAME, "")
    if not VISITOR_ID_RE.match(vid):
        vid = secrets.token_urlsafe(24)
        adopt_legacy_cat(vid)
    # каждый визит продлевает cookie на год; JavaScript её не видит (httponly)
    response.set_cookie(COOKIE_NAME, vid, max_age=365 * 86400, httponly=True,
                        samesite="lax", secure=COOKIE_SECURE)
    return vid


_hits: dict[str, deque] = {}
_hits_lock = threading.Lock()
HOUR = 3600


def take_turn(limits: list[tuple[str, int]], now: float) -> int:
    """Скользящее окно в 1 час. Возвращает 0, если можно, иначе — сколько секунд ждать."""
    with _hits_lock:
        if len(_hits) > 20000:   # чистим тех, кто давно не заходил
            for key in [k for k, q in _hits.items() if not q or q[-1] <= now - HOUR]:
                del _hits[key]
        wait = 0
        for key, limit in limits:
            q = _hits.setdefault(key, deque())
            while q and q[0] <= now - HOUR:
                q.popleft()
            if len(q) >= limit:
                wait = max(wait, int(q[0] + HOUR - now) + 1)
        if wait:
            return wait
        for key, _ in limits:
            _hits[key].append(now)
        return 0


LIMIT_TEXTS = {
    "chat": "*зевает и сворачивается клубком* Черныш устал болтать: не больше {n} сообщений в час. "
            "Загляни через {m} мин.",
    "voice": "*прижимает уши* Черныш устал слушать: не больше {n} голосовых в час. Загляни через {m} мин.",
    "action": "*прячется под диван* Слишком много суеты: не больше {n} действий в час. "
              "Загляни через {m} мин.",
}


def check_limit(kind: str, vid: str, request: Request, per_visitor: int, per_ip: int) -> None:
    ip = request.client.host if request.client else "unknown"
    wait = take_turn([(f"{kind}:v:{vid}", per_visitor), (f"{kind}:ip:{ip}", per_ip)], time.time())
    if wait:
        raise HTTPException(status_code=429,
                            detail=LIMIT_TEXTS[kind].format(n=per_visitor, m=max(1, (wait + 59) // 60)))


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=500)


class ActionIn(BaseModel):
    action: Literal["feed", "pet", "play"]


class TimeIn(BaseModel):
    period: Literal["auto", "morning", "day", "evening", "night"]


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/state")
def get_state(vid: str = Depends(visitor)):
    now = time.time()
    with visitor_lock(vid):
        state = load_state(vid, now)
        changes: list = []
        process_time(state, now, changes)
        if cat_exists(vid):   # просто заглянувших (и поисковых роботов) на диск не пишем
            save_state(vid, state)
        return {"changes": changes, "state": public_state(state, now)}


@app.post("/api/chat")
def chat(body: ChatIn, request: Request, vid: str = Depends(visitor)):
    text = body.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Пустое сообщение")
    check_limit("chat", vid, request, MESSAGES_PER_HOUR, IP_MESSAGES_PER_HOUR)
    now = time.time()
    with visitor_lock(vid):
        state = load_state(vid, now)
        changes: list = []
        process_time(state, now, changes)

        analysis = analyze_message(text)
        apply_message(state, analysis, now, changes)
        # Ритуал — только если кот не обижен (обиженный кот дуется, а не ластится)
        ritual = is_morning_ritual(state, now) and analysis["tone"] != "rude"
        today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if ritual and state.get("ritual_logged") != today:   # в журнал — один раз за утро
            state["ritual_logged"] = today
            add_event(state, now, "🌅 Утренний ритуал: голодный Черныш мнёт лапками, мурчит в ухо "
                                  "и бодается, требуя еды", changes)

        add_history(state, "user", text, now)
        reply, mode, note = make_chat_reply(state, now, analysis, ritual)
        add_history(state, "cat", reply, now)

        if analysis["tone"] != "rude" and state["offended"] > 0:
            state["offended"] -= 1
            if state["offended"] == 0:
                add_event(state, now, "😌 Черныш перестал дуться", changes)

        state["last_mode"], state["last_mode_note"] = mode, note
        save_state(vid, state)
        return {"reply": reply, "mode": mode, "mode_note": note,
                "analysis": {"tone": analysis["tone"], "tone_label": analysis["tone_label"],
                             "found": analysis["found"]},
                "changes": changes, "state": public_state(state, now)}


@app.post("/api/action")
def action(body: ActionIn, request: Request, vid: str = Depends(visitor)):
    check_limit("action", vid, request, ACTIONS_PER_HOUR, ACTIONS_PER_HOUR * 2)
    now = time.time()
    with visitor_lock(vid):
        state = load_state(vid, now)
        changes: list = []
        process_time(state, now, changes)
        handler, label = ACTIONS[body.action]
        reply_key = handler(state, now, changes)
        reply = _pick(ACTION_REPLIES[reply_key], _last_cat_text(state))
        add_history(state, "user", label, now, kind="action")
        add_history(state, "cat", reply, now)
        save_state(vid, state)
        return {"reply": reply, "mode": "action", "changes": changes, "state": public_state(state, now)}


@app.post("/api/reset")
def reset(vid: str = Depends(visitor)):
    now = time.time()
    with visitor_lock(vid):
        state = new_state(now)
        changes: list = []
        add_event(state, now, "🔄 Черныша сбросили: все шкалы и веса — начальные", changes)
        save_state(vid, state)
        return {"changes": changes, "state": public_state(state, now)}


@app.post("/api/time")
def set_time(body: TimeIn, vid: str = Depends(visitor)):
    now = time.time()
    with visitor_lock(vid):
        state = load_state(vid, now)
        changes: list = []
        process_time(state, now, changes)
        state["time_override"] = body.period
        if body.period == "auto":
            text = "🕒 Время суток снова берётся с часов компьютера"
        else:
            text = f"🕒 Для проверки включено время суток: {PERIODS[body.period]['label']}"
        add_event(state, now, text, changes)
        save_state(vid, state)
        return {"changes": changes, "state": public_state(state, now)}


@app.post("/api/skip")
def skip_time(vid: str = Depends(visitor)):
    """Для проверки: «промотать» 2 часа — как будто хозяина не было дома."""
    now = time.time()
    shift = 2 * 3600
    with visitor_lock(vid):
        state = load_state(vid, now)
        changes: list = []
        state["last_update"] -= shift
        for key in state["last_used"]:
            state["last_used"][key] -= shift
        add_event(state, now, "⏩ Для проверки промотали 2 часа", changes)
        process_time(state, now, changes)
        save_state(vid, state)
        return {"changes": changes, "state": public_state(state, now)}


AUDIO_TYPES = {"audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp3", "audio/ogg", "audio/flac",
               "audio/aac", "audio/aiff", "audio/webm"}
MAX_AUDIO_BYTES = 5 * 1024 * 1024


@app.post("/api/transcribe")
async def transcribe(request: Request, vid: str = Depends(visitor)):
    """Запасной голосовой ввод: страница присылает запись, Gemini возвращает текст.
    Нужен, когда браузер не умеет распознавать речь сам (Firefox, Яндекс Браузер, Opera…)."""
    data = await request.body()  # сначала дочитываем, иначе соединение оборвётся без ответа
    check_limit("voice", vid, request, MESSAGES_PER_HOUR, IP_MESSAGES_PER_HOUR)
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime not in AUDIO_TYPES:
        raise HTTPException(status_code=415, detail="Нужна аудиозапись (WAV, MP3, OGG…)")
    if not data:
        raise HTTPException(status_code=400, detail="Пустая запись")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Запись слишком длинная — скажи покороче")
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=503,
                            detail="Голосовой ввод в этом браузере работает через Gemini — нужен ключ в .env")
    text, error = await run_in_threadpool(transcribe_audio, data, mime)
    if text is None:
        raise HTTPException(status_code=502, detail=f"Не удалось распознать речь: {error}")
    return {"text": text}


if __name__ == "__main__":
    import uvicorn

    port = _env_int("PORT", 8000)
    print(f"Черныш проснулся: откройте http://127.0.0.1:{port}")
    # proxy_headers: за Nginx настоящий IP посетителя приходит в X-Forwarded-For (нужно для лимитов)
    uvicorn.run("main:app", host="127.0.0.1", port=port, proxy_headers=True, forwarded_allow_ips="127.0.0.1")
