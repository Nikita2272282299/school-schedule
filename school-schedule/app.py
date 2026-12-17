#!/usr/bin/env python3
"""
Расписание 8Г — маленький сервер без внешних зависимостей.

Что делает:
  * забирает Google-таблицу как CSV и вытаскивает из неё колонку нужного класса;
  * копит дни в days_store.json, чтобы неделя не пропадала, когда в таблице остаётся один день;
  * отдаёт сайт (index.html) и JSON по адресу /api/schedule.

Настройки (всё необязательно, можно задать переменными окружения на Render):
  SPREADSHEET_ID  id таблицы
  CLASS_CODE      класс, по умолчанию "8г"
  EXTRA_GIDS      gid дополнительных вкладок через запятую, если дни лежат на разных вкладках
  KEEPALIVE       "0" — выключить самопинг (нужен, чтобы бесплатный Render не засыпал)
  DATA_DIR        куда писать days_store.json (на бесплатном Render файловая
                  система эфемерна: файл переживёт работу, но не рестарт/деплой;
                  для надёжности подключите Render Disk и укажите DATA_DIR)
  VAPID_PRIVATE_KEY  ключ для push-уведомлений (base64url или PEM); если не
                  задан, ключ создаётся сам и лежит в DATA_DIR/vapid.json.
                  Клиент при каждом открытии сайта заново присылает подписку,
                  поэтому смена ключей не ломает уведомления.
  WATCH_SECONDS   как часто сервер сам проверяет таблицу, по умолчанию 180;
                  "0" — проверять только при запросах сайта

Push-уведомления: при появлении нового дня или изменении уроков сервер шлёт
Web Push всем подписанным телефонам. Подписки и ключи лежат в DATA_DIR.
"""
import base64
import csv
import gzip
import io
import json
import os
import re
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

try:
    from pywebpush import WebPushException, webpush
    PUSH_OK = True
except Exception:  # библиотека не установлена — сайт работает, уведомления нет
    PUSH_OK = False

BASE = Path(__file__).resolve().parent
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "1OtsY3sw2MqQXUg9FA0GXNbYboSwTw33og-rAn9CofOE")
CLASS_CODE = os.getenv("CLASS_CODE", "8г")
EXTRA_GIDS = [g.strip() for g in os.getenv("EXTRA_GIDS", "").split(",") if g.strip()]
SELF_URL = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("SELF_URL") or "https://school-schedule-4ldw.onrender.com"
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/edit"
TZ = timezone(timedelta(hours=5))  # Пермь
CACHE_TTL = 90          # сек: как часто ходим в таблицу
FORCE_COOLDOWN = 10     # сек: защита от частых «обновить»
KEEP_DAYS = 30
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE / 'data')))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE_FILE = DATA_DIR / "days_store.json"
VAPID_FILE = DATA_DIR / "vapid.json"
PUSH_FILE = DATA_DIR / "push_subs.json"
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", SELF_URL.rstrip("/"))

MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
          "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
WEEKDAYS = {"понедельник": 0, "вторник": 1, "среда": 2, "четверг": 3, "пятница": 4,
            "суббота": 5, "воскресенье": 6}
WD_NAMES = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
              "сентября", "октября", "ноября", "декабря"]
# Звонки (по вашей таблице) — нужны, только если в строке нет времени
BELLS = {1: "8:00-8:40", 2: "8:50-9:30", 3: "9:45-10:25", 4: "10:40-11:20", 5: "11:35-12:15",
         6: "12:25-13:05", 7: "13:15-13:55", 8: "14:00-14:40", 9: "14:55-15:35", 10: "15:50-16:30",
         11: "16:45-17:25", 12: "17:35-18:15", 13: "18:20-19:00"}

DATE_RE = re.compile(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")", re.I)
DOT_DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?")
TIME_RE = re.compile(r"(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})")
CLASS_RE = re.compile(r"^\d{1,2}[а-яёa-z]$")
LOOKALIKE = str.maketrans({"a": "а", "e": "е", "o": "о", "c": "с", "p": "р", "x": "х",
                           "y": "у", "k": "к", "m": "м", "t": "т", "h": "н", "b": "в", "r": "г"})


def now_perm():
    return datetime.now(TZ)


def norm(s):
    s = re.sub(r"\s+", "", (s or "").lower())
    return s.translate(LOOKALIKE)


# ============ РАЗБОР ТАБЛИЦЫ ============

def closest_date(day, month, today):
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - today).days) < abs((best - today).days):
            best = d
    return best


def closest_weekday(wd, today):
    for off in (0, 1, -1, 2, -2, 3, -3):
        d = today + timedelta(days=off)
        if d.weekday() == wd:
            return d
    return today


def day_header(cells, today):
    """Строка вида «13 октября | Вторник» → date, иначе None."""
    if any(TIME_RE.search(c) for c in cells[:4]):
        return None
    found_date = None
    found_wd = None
    for c in cells:
        low = c.lower().strip()
        if not low or len(low) > 40:
            continue
        m = DATE_RE.search(low)
        if m and found_date is None:
            found_date = closest_date(int(m.group(1)), MONTHS[m.group(2)], today)
        m2 = DOT_DATE_RE.fullmatch(low)
        if m2 and found_date is None and 1 <= int(m2.group(2)) <= 12 and 1 <= int(m2.group(1)) <= 31:
            found_date = closest_date(int(m2.group(1)), int(m2.group(2)), today)
        for name, idx in WEEKDAYS.items():
            if low == name or low.startswith(name + ","):
                found_wd = idx
    if found_date:
        return found_date
    if found_wd is not None:
        return closest_weekday(found_wd, today)
    return None


ROOM_WORDS = ("спортзал", "стадион", "актовый зал", "библиотека", "столовая",
              "мастерская", "бассейн")
# хвост-кабинет: «313», «319/221», «210а», «305, 407»
ROOM_TAIL = re.compile(r"^(.*[A-Za-zА-Яа-яЁё].*?)\s*(?:каб\.?\s*)?"
                       r"(\d{2,3}[A-Za-zА-Яа-яЁё]?(?:\s*[/,]\s*\d{1,3}[A-Za-zА-Яа-яЁё]?)*)$")


def split_lesson(text):
    """Разделяет предмет и кабинет.

    «Физика, Алг (305(2),407)» → («Физика, Алг», «305(2),407»)
    «Англ 319/221» → («Англ», «319/221»)
    «Физкультура спортзал» → («Физкультура», «спортзал»)
    """
    text = re.sub(r"\s+", " ", text or "").strip()
    # Only numeric parenthesized suffixes are rooms, not «химия (пр)».
    m = re.match(r"^(.*?)\s*\((\d{2,4}[\dА-Яа-яA-Za-z(),/\s]*)\)$", text)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m = re.match(r"^(.*?)\s*(?:каб\.?\s*)?(\d{2,4}[А-Яа-яA-Za-z]?(?:\(\d+\))?(?:\s*[/,]\s*\d{2,4}[А-Яа-яA-Za-z]?(?:\(\d+\))?)*)$", text, re.I)
    if m and len(m.group(1).strip()) >= 3:
        return m.group(1).strip(' ,;-'), m.group(2).strip()
    low = text.lower()
    for word in ROOM_WORDS:
        if low.endswith(" " + word) and len(text) > len(word) + 2:
            return text[:-len(word)].strip(" ,-"), text[-len(word):].strip()
    m = ROOM_TAIL.match(text)
    if m and len(m.group(1).strip(" ,-")) >= 3:
        return m.group(1).strip(" ,-"), m.group(2).strip()
    return text, ""


def clean_time(t):
    m = TIME_RE.search(t or "")
    if not m:
        return ""
    return f"{int(m.group(1))}:{m.group(2)}-{int(m.group(3))}:{m.group(4)}"


NOTE_CELL_RE = (
    re.compile(r"^\s*с\s+\d{1,2}[:.]\d{2}\b", re.I),
    re.compile(r"^\s*к\s+\d{1,2}[:.]\d{2}\b", re.I),
    re.compile(r"^\s*(приходить|приходим|сбор|линейка|медосмотр|экскурси|собрание|родительск)", re.I),
    re.compile(r"\bв\s+\d{2,3}\s*каб(?:инет[еа]?)?\.?\s*$", re.I),
)


EXAM_START_RE = re.compile(
    r"(?:экзамен|огэ|егэ|впр|собеседован|олимпиад|диагностик|зач[её]т|"
    r"пробн\w*\s+(?:экзамен|огэ|егэ)|итогов\w*\s+(?:собеседован|сочинен|аттестац)|защит\w*\s+проект)",
    re.I,
)
ROOM_ONLY_RE = re.compile(
    r"^(?:в\s+)?(?:каб(?:инет[еа]?)?\.?|ауд(?:итори[яи])?\.?)\s*"
    r"(\d{2,4}[а-яa-z]?(?:\s*[/,]\s*\d{2,4}[а-яa-z]?)*)\.?$",
    re.I,
)
EXAM_CONT_RE = re.compile(
    r"^(?:по|на|в|с|до|к|для|и|или|каб\.?|ауд\.?|кабинет|аудитор|актов|спортзал|библиотек|\d{1,2}[:.]\d{2})\b",
    re.I,
)
EXAM_BARE_RE = re.compile(
    r"^(?:(?:\d{1,2}[:.]\d{2}\s*[-–—]?\s*)|(?:с\s+\d{1,2}[:.]\d{2}\s*))?"
    r"(?:экзамен|огэ|егэ|впр|пробн\w*\s+экзамен|зач[её]т|олимпиада|собеседование)\.?$",
    re.I,
)
EXAM_EXPAND = (
    (re.compile(r"\bпо\s+русск(?:\.|ому)?\s*(?:язык[уе]?|яз\.?)?\b", re.I), "по русскому языку"),
    (re.compile(r"\bпо\s+матем(?:ат)?\.?(?!\w)", re.I), "по математике"),
    (re.compile(r"\bпо\s+англ(?:\.|ийскому)?(?:\s*яз\.?)?(?!\w)", re.I), "по английскому языку"),
    (re.compile(r"\bпо\s+общ(?:еств)?\.?(?!\w)", re.I), "по обществознанию"),
    (re.compile(r"\bпо\s+инф(?:орм)?\.?(?!\w)", re.I), "по информатике"),
    (re.compile(r"\bпо\s+истор\.?(?!\w)", re.I), "по истории"),
    (re.compile(r"\bпо\s+геогр(?:аф)?\.?(?!\w)", re.I), "по географии"),
    (re.compile(r"\bпо\s+биол(?:ог)?\.?(?!\w)", re.I), "по биологии"),
    (re.compile(r"\bпо\s+литер(?:ат)?\.?(?!\w)", re.I), "по литературе"),
    (re.compile(r"\bпо\s+физ\.?(?!\w)", re.I), "по физике"),
    (re.compile(r"\bпо\s+хим\.?(?!\w)", re.I), "по химии"),
    (re.compile(r"\bпо\s+алгебр?\.?(?!\w)", re.I), "по алгебре"),
    (re.compile(r"\bпо\s+геом(?:етр)?\.?(?!\w)", re.I), "по геометрии"),
)


def _fmt_hm(total_mins):
    return f"{total_mins // 60}:{total_mins % 60:02d}"


def _parse_time_bounds(time_str):
    m = TIME_RE.search(time_str or "")
    if not m:
        return None, None
    return int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))


def parse_exam_text(text):
    """Разбирает строку экзамена/события в (subject, room, explicit_start, explicit_end)."""
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s or not EXAM_START_RE.search(s):
        return None
    exp_start = None
    exp_end = None
    txt = s
    rng = re.search(r"(?:с\s+)?(\d{1,2})[:.](\d{2})\s*(?:[-–—]|до)\s*(\d{1,2})[:.](\d{2})", txt, re.I)
    if rng:
        exp_start = int(rng.group(1)) * 60 + int(rng.group(2))
        exp_end = int(rng.group(3)) * 60 + int(rng.group(4))
        txt = txt.replace(rng.group(0), " ", 1)
    else:
        st_m = re.search(r"(?:^|\s)(?:с\s+|в\s+)?(\d{1,2})[:.](\d{2})\s*[-–—:]?\s*", txt, re.I)
        if st_m:
            hh, mm = int(st_m.group(1)), int(st_m.group(2))
            if 7 <= hh <= 21 and mm < 60:
                exp_start = hh * 60 + mm
                txt = txt.replace(st_m.group(0), " ", 1)
        en_m = re.search(r"\bдо\s+(\d{1,2})[:.](\d{2})\b", txt, re.I)
        if en_m:
            hh, mm = int(en_m.group(1)), int(en_m.group(2))
            if 7 <= hh <= 22 and mm < 60:
                exp_end = hh * 60 + mm
                txt = txt.replace(en_m.group(0), " ", 1)
    rooms = []

    def _collect(m):
        for p in re.split(r"\s*[,/]\s*", m.group(1)):
            v = p.strip()
            if v and v not in rooms:
                rooms.append(v)
        return " "

    txt = re.sub(
        r"(?:в\s+)?(?:каб(?:инет[еа]?)?\.?|ауд(?:итори[яи])?\.?)\s*"
        r"(\d{2,4}[а-яa-z]?(?:\s*[/,]\s*\d{2,4}[а-яa-z]?)*)\.?\b",
        _collect,
        txt,
        flags=re.I,
    )
    txt = re.sub(
        r"\bв\s+(\d{2,4}[а-яa-z]?)\s*(?:каб(?:инет[еа]?)?\.?|ауд\.?)\b",
        _collect,
        txt,
        flags=re.I,
    )
    if not rooms:
        tm = re.match(r"^(.*?)\s+(\d{3,4}[а-яa-z]?(?:\s*[/,]\s*\d{3,4}[а-яa-z]?)*)$", txt)
        if tm and len(tm.group(1).strip()) >= 4:
            for p in re.split(r"\s*[,/]\s*", tm.group(2)):
                v = p.strip()
                if v and v not in rooms:
                    rooms.append(v)
            txt = tm.group(1)
    for pat, repl in EXAM_EXPAND:
        txt = pat.sub(repl, txt)
    txt = re.sub(r"\s+", " ", txt).strip(" -–—:,;")
    if not txt:
        txt = "Экзамен"
    txt = txt[0].upper() + txt[1:]
    return txt, "/".join(rooms), exp_start, exp_end


def merge_exam_lessons(lessons):
    """Склеивает многострочные экзамены/события («9.00 - экзамен» + «по русск. языку» + «каб. 409»)."""
    if not lessons:
        return lessons
    out = []
    i = 0
    while i < len(lessons):
        cur = lessons[i]
        raw = (cur.get("raw") or "").strip()
        if not raw or not EXAM_START_RE.search(raw):
            out.append(cur)
            i += 1
            continue
        parts = [raw]
        last = cur
        j = i + 1
        has_subj = not bool(EXAM_BARE_RE.match(raw))
        while j < len(lessons):
            nxt = lessons[j]
            nr = (nxt.get("raw") or "").strip()
            if not nr or EXAM_START_RE.search(nr):
                break
            is_room = bool(ROOM_ONLY_RE.match(nr))
            is_cont = bool(EXAM_CONT_RE.match(nr))
            _, nxt_room = split_lesson(nr)
            is_bare_subj = (not has_subj) and (not nxt_room) and len(nr) <= 36
            if not (is_room or is_cont or is_bare_subj):
                break
            parts.append(nr)
            if not is_room:
                has_subj = True
            last = nxt
            j += 1
        merged_raw = " ".join(parts)
        parsed = parse_exam_text(merged_raw)
        if parsed:
            subj, room, exp_start, exp_end = parsed
            c_start, c_end = _parse_time_bounds(cur.get("time", ""))
            _, l_end = _parse_time_bounds(last.get("time", ""))
            st = exp_start if exp_start is not None else c_start
            en = exp_end if exp_end is not None else (l_end if l_end is not None else c_end)
            if st is not None and en is not None and en <= st:
                en = l_end if (l_end is not None and l_end > st) else (st + 40)
            time_str = f"{_fmt_hm(st)}-{_fmt_hm(en)}" if (st is not None and en is not None) else cur.get("time", "")
            n1 = str(cur.get("n", "")).strip()
            n2 = str(last.get("n", "")).strip()
            if n1 and n2 and n1 != n2 and "–" not in n1 and "-" not in n1:
                num_val = f"{n1}–{n2}"
            else:
                num_val = cur.get("n")
            clean_raw = f"{subj} каб. {room}" if room else subj
            entry = dict(cur)
            entry["n"] = num_val
            entry["time"] = time_str
            entry["raw"] = clean_raw
            if "subject" in cur or "room" in cur:
                entry["subject"] = subj
                entry["room"] = room
            out.append(entry)
        else:
            out.append(cur)
        i = j
    return out


def is_note_cell(text):
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s or EXAM_START_RE.search(s):
        return False
    return any(p.search(s) for p in NOTE_CELL_RE)


def parse_sheet(rows, class_code, today):
    """Возвращает (days, class_found). days: {iso: {...}}."""
    target = norm(class_code)
    days = {}
    class_found = False
    cur = None
    col = None
    first_class_col = 3

    def finish(day):
        if day is None or not day["has_class"]:
            return
        lessons = [day["lessons"][n] for n in sorted(day["lessons"])]
        while lessons and not lessons[-1]["raw"]:
            lessons.pop()
        if not any(l["raw"] for l in lessons):
            lessons = []
        notes = list(day.get("notes", []))
        iso = day["date"].isoformat()
        old = days.get(iso)
        if old is not None:
            by = {str(l["n"]): l for l in old["lessons"]}
            for l in lessons:
                k = str(l["n"])
                prev = by.get(k)
                if prev and prev["raw"] and l["raw"] and prev["raw"] != l["raw"]:
                    l = dict(l, raw=prev["raw"] + " / " + l["raw"])
                    l["subject"], l["room"] = split_lesson(l["raw"])
                if l["raw"] or not prev:
                    by[k] = l
            lessons = sorted(by.values(), key=lambda x: (int(re.match(r"\d+", str(x["n"])).group(0)) if re.match(r"\d+", str(x["n"])) else 99, str(x["n"])))
            for nt in old.get("notes", []):
                if nt not in notes:
                    notes.append(nt)
        lessons = merge_exam_lessons(lessons)
        if old is None or lessons or notes or not old["lessons"]:
            entry = {
                "date": iso,
                "weekday": WD_NAMES[day["date"].weekday()],
                "lessons": lessons,
            }
            if notes:
                entry["notes"] = notes
            days[iso] = entry

    for row in rows:
        cells = [(c or "").strip() for c in row]
        if not any(cells):
            continue

        # Шапку с классами проверяем раньше даты: под датой в той же строке
        # часто стоит день недели («12 ноября | ЧЕТВЕРГ»), и раньше такая
        # строка ошибочно считалась заголовком дня — весь блок пропускался.
        norm_cells = [norm(c) for c in cells]
        class_cols = [i for i, c in enumerate(norm_cells) if CLASS_RE.match(c)]
        if len(class_cols) >= 3:  # строка-шапка с названиями классов
            if cur is None:
                cur = {"date": today, "has_class": False, "lessons": {}, "notes": []}
            first_class_col = class_cols[0]
            if target in norm_cells:
                col = norm_cells.index(target)
                cur["has_class"] = True
                class_found = True
            else:
                col = None
            continue

        dh = day_header(cells, today)
        if dh:
            finish(cur)
            cur = {"date": dh, "has_class": False, "lessons": {}, "notes": []}
            col = None
            continue

        if cur is None or col is None:
            continue

        left = cells[:first_class_col]
        num = next((int(c) for c in left if re.fullmatch(r"\d{1,2}", c)), None)
        if num is None:
            continue
        time_str = next((clean_time(c) for c in left if TIME_RE.search(c)), "") or BELLS.get(num, "")
        text = cells[col] if col < len(cells) else ""
        if is_note_cell(text):
            nt = re.sub(r"\s+", " ", text).strip()
            nt = re.sub(r"\b(\d{1,2})\.(\d{2})\b", r"\1:\2", nt)
            nt = nt[0].upper() + nt[1:]
            if nt not in cur["notes"]:
                cur["notes"].append(nt)
            continue
        if num in cur["lessons"] and cur["lessons"][num]["raw"]:
            previous = cur["lessons"][num]["raw"]
            if not text or text == previous:
                continue
            text = previous + " / " + text
        subject, room = split_lesson(text)
        cur["lessons"][num] = {"n": num, "time": time_str, "subject": subject, "room": room, "raw": text}

    finish(cur)
    return days, class_found


# ============ PUSH-УВЕДОМЛЕНИЯ ============

_psave_warned = False

def b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _vapid_normalize(private_key):
    """Принимает raw base64url или PEM → (raw base64url, публичный base64url)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    s = private_key.strip()
    if "BEGIN" in s:
        key = serialization.load_pem_private_key(s.replace("\\n", "\n").encode("utf-8"), password=None)
    else:
        raw = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        key = ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    pub = key.public_key().public_bytes(serialization.Encoding.X962,
                                        serialization.PublicFormat.UncompressedPoint)
    return b64u(raw), b64u(pub)


def load_vapid():
    """Ключи из env, из файла или новые (файл в DATA_DIR)."""
    env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    try:
        if env_priv:
            return _vapid_normalize(env_priv)
        try:
            with open(VAPID_FILE, "r", encoding="utf-8") as f:
                j = json.load(f)
            priv, pub = _vapid_normalize(j["private"])
            return priv, pub
        except Exception:
            pass
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        raw = key.private_numbers().private_value.to_bytes(32, "big")
        priv = b64u(raw)
        pub = b64u(key.public_key().public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint))
        try:
            with open(VAPID_FILE, "w", encoding="utf-8") as f:
                json.dump({"private": priv, "public": pub}, f)
        except Exception as e:
            print(f"[warn] не удалось сохранить {VAPID_FILE}: {e}")
        return priv, pub
    except Exception as e:
        print(f"[warn] VAPID-ключи недоступны: {e}")
        return "", ""


VAPID_PRIVATE_PEM, VAPID_PUBLIC_KEY = load_vapid()
_push_lock = threading.Lock()
_subs = {}
_notify_ready = False


def load_push():
    global _subs
    try:
        with open(PUSH_FILE, "r", encoding="utf-8") as f:
            _subs = json.load(f).get("subs", {})
    except Exception:
        _subs = {}


def save_push():
    global _psave_warned
    try:
        with open(PUSH_FILE, "w", encoding="utf-8") as f:
            json.dump({"subs": _subs}, f, ensure_ascii=False)
    except Exception as e:
        if not _psave_warned:
            _psave_warned = True
            print(f"[warn] не удалось сохранить {PUSH_FILE}: {e}")


def valid_subscription(sub):
    if not isinstance(sub, dict):
        return False
    endpoint = sub.get("endpoint")
    keys = sub.get("keys") or {}
    return (isinstance(endpoint, str) and endpoint.startswith("https://") and len(endpoint) < 2000
            and bool(keys.get("p256dh")) and bool(keys.get("auth")))


def add_subscription(sub):
    endpoint = sub["endpoint"]
    clean = {"endpoint": endpoint, "ts": int(time.time()),
             "keys": {"p256dh": sub["keys"]["p256dh"], "auth": sub["keys"]["auth"]}}
    with _push_lock:
        _subs[endpoint] = clean
        if len(_subs) > 500:  # защита от бесконечного роста
            for k in sorted(_subs, key=lambda e: _subs[e].get("ts", 0))[:len(_subs) - 500]:
                _subs.pop(k, None)
    save_push()
    return len(_subs)


def remove_subscription(endpoint):
    with _push_lock:
        _subs.pop(endpoint, None)
    save_push()


def _send_push(sub, payload):
    return webpush(subscription_info=sub,
                   data=json.dumps(payload, ensure_ascii=False),
                   vapid_private_key=VAPID_PRIVATE_PEM,
                   vapid_claims={"sub": VAPID_SUBJECT},
                   ttl=3600, timeout=10)


def push_ready():
    return PUSH_OK and bool(VAPID_PRIVATE_PEM and VAPID_PUBLIC_KEY)


def broadcast(events):
    """Рассылает события всем телефонам; мёртвые подписки удаляет."""
    if not push_ready() or not events:
        return
    with _push_lock:
        targets = list(_subs.values())
    dead = []
    for sub in targets:
        for ev in events:
            try:
                _send_push(sub, ev)
            except WebPushException as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (401, 403, 404, 410):  # подписка мертва или ключ сменился
                    dead.append(sub.get("endpoint"))
                else:
                    print(f"[push] {code}: {str(e)[:200]}")
                break
            except Exception as e:
                print(f"[push] {type(e).__name__}: {str(e)[:200]}")
                break
    if dead:
        with _push_lock:
            for endpoint in dead:
                _subs.pop(endpoint, None)
        save_push()


def _lesson_line(l):
    return f"{l.get('n')}. {l.get('subject') or '—'}"


def build_event(iso, day, old, is_new):
    """Текст уведомления об одном дне."""
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return None
    when = f"{d.day} {MONTHS_GEN[d.month - 1]}"
    lessons = [l for l in day.get("lessons", []) if l.get("raw")]
    old_map = {l.get("n"): l for l in (old or {}).get("lessons", []) if l.get("raw")}
    new_map = {l.get("n"): l for l in lessons}
    if is_new or not old_map:
        title = f"Расписание на {when}"
        if lessons:
            body = ", ".join(_lesson_line(l) for l in lessons[:4])
            if len(lessons) > 4:
                body += f" и ещё {len(lessons) - 4}"
        else:
            body = "Уроков нет"
        return {"title": title, "body": body, "tag": iso, "url": f"/?day={iso}"}
    parts = []
    for n in sorted(set(old_map) | set(new_map)):
        a, b = old_map.get(n), new_map.get(n)
        if a and not b:
            parts.append(f"− {n}. {a.get('subject') or '—'}")
        elif b and not a:
            parts.append(f"+ {n}. {b.get('subject') or '—'}")
        elif a.get("subject") != b.get("subject"):
            parts.append(f"{n}. {a.get('subject') or '—'} → {b.get('subject') or '—'}")
        elif a.get("room") != b.get("room"):
            parts.append(f"{n}. {b.get('subject') or '—'}: каб. {a.get('room') or '—'} → {b.get('room') or '—'}")
        elif a.get("time") != b.get("time"):
            parts.append(f"{n}. {a.get('time')} → {b.get('time')}")
    if not parts:
        parts.append("Расписание обновилось")
    body = ", ".join(parts[:3])
    if len(parts) > 3:
        body += f" и ещё {len(parts) - 3}"
    return {"title": f"Изменения на {when}", "body": body, "tag": iso, "url": f"/?day={iso}"}


# ============ ЗАГРУЗКА И КЭШ ============

_lock = threading.Lock()          # защищает _state/_store/_meta (только данные, без сети)
_fetch_lock = threading.Lock()    # гарантирует, что одновременно идёт максимум один фетч
_save_warned = False
_state = {"ts": 0.0, "ok": False, "error": "", "updated": 0, "fresh": set()}
_store = {}
_meta = {}   # iso -> {h: хэш уроков, first: когда появилось, changed: когда менялось}


def load_store():
    global _store, _meta, _notify_ready
    try:
        with open(STORE_FILE, "r", encoding="utf-8") as f:
            j = json.load(f)
            _store = j.get("days", {})
            _meta = j.get("meta", {})
    except Exception:
        _store, _meta = {}, {}
    # первый запуск с пустым хранилищем не должен разослать всё расписание
    _notify_ready = bool(_store)


def save_store():
    global _save_warned
    try:
        with open(STORE_FILE, "w", encoding="utf-8") as f:
            json.dump({"days": _store, "meta": _meta}, f, ensure_ascii=False)
    except Exception as e:
        if not _save_warned:
            _save_warned = True
            print(f"[warn] не удалось сохранить {STORE_FILE}: {e}")


class SheetHTMLParser(HTMLParser):
    """Expand only explicit colspan/rowspan: never guess from adjacent CSV cells."""
    def __init__(self):
        super().__init__()
        self.tables = []
        self.grid = None
        self.ri = -1
        self.ci = 0
        self.capture = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'table':
            self.grid = []
            self.ri = -1
        elif self.grid is not None and tag == 'tr':
            self.ri += 1
            self.ci = 0
            while len(self.grid) <= self.ri:
                self.grid.append({})
        elif self.grid is not None and self.ri >= 0 and tag == 'td':
            while self.ci in self.grid[self.ri]:
                self.ci += 1
            self.cs = min(200, max(1, int(attrs.get('colspan', 1))))
            self.rs = min(200, max(1, int(attrs.get('rowspan', 1))))
            self.text = []
            self.capture = True
        elif self.capture and tag == 'br':
            self.text.append(' ')

    def handle_data(self, data):
        if self.capture:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == 'td' and self.capture:
            value = re.sub(r'\s+', ' ', ''.join(self.text)).strip()
            for y in range(self.rs):
                while len(self.grid) <= self.ri + y:
                    self.grid.append({})
                for x in range(self.cs):
                    self.grid[self.ri + y][self.ci + x] = value
            self.ci += self.cs
            self.capture = False
        elif tag == 'table' and self.grid is not None:
            rows = [[r.get(i, '') for i in range(max(r, default=-1) + 1)] for r in self.grid]
            if any(sum(bool(CLASS_RE.match(norm(c))) for c in r) >= 3 for r in rows):
                self.tables.extend(rows)
            self.grid = None


def parse_sheet_html(text):
    parser = SheetHTMLParser()
    parser.feed(text)
    return parser.tables


def fetch_csv(gid=None):
    # Keep the public function name for scripts; prefer HTML with merge metadata.
    base = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}"
    suffix = f"&gid={gid}" if gid else ""
    for path in ("/htmlview?widget=true", "/export?format=csv"):
        try:
            req = urllib.request.Request(base + path + suffix, headers={"User-Agent": "Mozilla/5.0 (school-schedule)"})
            with urllib.request.urlopen(req, timeout=12) as r:
                data = r.read().decode("utf-8-sig", errors="replace")
            rows = parse_sheet_html(data) if data.lstrip().startswith('<') else list(csv.reader(io.StringIO(data)))
            if any(sum(bool(CLASS_RE.match(norm(c))) for c in row) >= 3 for row in rows):
                return rows
        except Exception:
            if path.endswith('csv'):
                raise
    raise ValueError('В ответе Google нет таблицы с классами')


def _needs_refresh(force):
    age = time.time() - _state["ts"]
    if force and age < FORCE_COOLDOWN:
        return False
    if not force and _state["ok"] and age < CACHE_TTL:
        return False
    if not force and not _state["ok"] and _state["ts"] and age < 15:
        return False
    return True


def refresh(force=False):
    """Обновляет данные при необходимости.

    Сетевой запрос идёт БЕЗ удержания _lock, поэтому запросы к /api/schedule
    не ждут чужой загрузки таблицы. Одновременно идёт максимум один фетч.
    """
    if not _needs_refresh(force):
        return
    if not _fetch_lock.acquire(blocking=False):
        return  # обновление уже идёт — отдадим то, что есть
    try:
        today = now_perm().date()
        found_any, errors, updates = False, [], {}
        for gid in [None] + EXTRA_GIDS:
            try:
                rows = fetch_csv(gid)
                days, found = parse_sheet(rows, CLASS_CODE, today)
                found_any = found_any or found
                updates.update(days)
            except Exception as e:  # сеть / доступ к таблице
                errors.append(f"{type(e).__name__}: {e}")
        now_ts = int(time.time())
        fresh = set()
        events = []
        today_iso = today.isoformat()
        with _lock:
            notify = _notify_ready
            for iso, d in updates.items():
                old = _store.get(iso)
                h = json.dumps(d.get("lessons", []), sort_keys=True, ensure_ascii=False)
                m = _meta.get(iso)
                is_new = m is None
                changed = False
                if is_new:
                    _meta[iso] = {"h": h, "first": now_ts, "changed": 0}
                elif m["h"] != h:
                    m["h"], m["changed"] = h, now_ts
                    changed = True
                _store[iso] = d
                fresh.add(iso)
                if notify and iso >= today_iso and (is_new or changed):
                    ev = build_event(iso, d, old, is_new)
                    if ev:
                        events.append(ev)
            _state["ts"] = time.time()
            if errors and not fresh and not found_any:
                _state["ok"] = False
                _state["error"] = "Не удалось загрузить таблицу. Показаны сохранённые данные."
            elif not found_any:
                _state["ok"] = False
                _state["error"] = f"Класс {CLASS_CODE.upper()} не найден в таблице."
            else:
                _state["ok"] = True
                _state["error"] = ""
                _state["updated"] = now_ts
                _state["fresh"] = fresh
                cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
                for k in [k for k in _store if k < cutoff]:
                    del _store[k]
            if found_any:
                globals()["_notify_ready"] = True
        save_store()
        if events:
            threading.Thread(target=broadcast, args=(events[:3],), daemon=True).start()
    finally:
        _fetch_lock.release()


def build_payload(force=False):
    # Данные уже есть → отдаём сразу и обновляем в фоне (stale-while-revalidate).
    # Холодный старт (данных нет) или явное «обновить» → ждём загрузку.
    if not force and _store:
        if _needs_refresh(False):
            threading.Thread(target=refresh, daemon=True).start()
    else:
        refresh(force)
    with _lock:
        store_snapshot = dict(_store)
        state = dict(_state)
        meta_snapshot = dict(_meta)
    today = now_perm().date()
    lo, hi = (today - timedelta(days=21)).isoformat(), (today + timedelta(days=21)).isoformat()
    out = []
    for iso in sorted(store_snapshot):
        if lo <= iso <= hi:
            d = dict(store_snapshot[iso])
            d["live"] = iso in state["fresh"]
            m = meta_snapshot.get(iso) or {}
            d["first"] = m.get("first", 0)
            d["changed"] = m.get("changed", 0)
            out.append(d)
    return {
        "class": CLASS_CODE.upper(),
        "ok": state["ok"],
        "error": state["error"],
        "updated": state["updated"],
        "server_time": int(time.time()),
        "sheet_url": SHEET_URL,
        "days": out,
    }


# ============ HTTP ============

STATIC = {
    "/config.js": ("config.js", "application/javascript; charset=utf-8", "no-cache"),
    "/offline-data.js": ("offline-data.js", "application/javascript; charset=utf-8", "no-cache"),
    "/assets/fonts/manrope-cyrillic-400-800-normal.woff2": ("assets/fonts/manrope-cyrillic-400-800-normal.woff2", "font/woff2", "public, max-age=31536000, immutable"),
    "/assets/fonts/manrope-latin-400-800-normal.woff2": ("assets/fonts/manrope-latin-400-800-normal.woff2", "font/woff2", "public, max-age=31536000, immutable"),
    "/": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/index.html": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8", "no-cache"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8", "no-cache"),
    "/icon.svg": ("icon.svg", "image/svg+xml", "public, max-age=604800"),
    "/icon-192.png": ("icon-192.png", "image/png", "public, max-age=604800"),
    "/icon-512.png": ("icon-512.png", "image/png", "public, max-age=604800"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", "public, max-age=604800"),
    "/favicon.ico": ("icon-192.png", "image/png", "public, max-age=604800"),
}

# файлы отдаются из памяти: диск читается только при изменении файла
_static_cache = {}


def static_cached(f):
    """(сырые байты, gzip-версия) с перепроверкой по mtime и размеру."""
    st = f.stat()
    hit = _static_cache.get(f.name)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2], hit[3]
    raw = f.read_bytes()
    gz = gzip.compress(raw, 6) if len(raw) > 512 else None
    _static_cache[f.name] = (st.st_mtime, st.st_size, raw, gz)
    return raw, gz


class Handler(BaseHTTPRequestHandler):
    server_version = "Schedule8G/2.0"
    protocol_version = "HTTP/1.1"   # keep-alive: меньше соединений на загрузку

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype, cache="no-store", head=False, etag=None, gz=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        ae = (self.headers.get("Accept-Encoding") or "").lower()
        compressible = ctype.startswith("text/") or "json" in ctype or "javascript" in ctype or "svg" in ctype
        encoding = None
        if gz is not None and "gzip" in ae and compressible:
            body, encoding = gz, "gzip"
        elif gz is None and len(body) > 512 and "gzip" in ae and compressible:
            body, encoding = gzip.compress(body, 6), "gzip"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _not_modified(self, etag, cache):
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, code, obj, head=False):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return self._send(code, body, "application/json; charset=utf-8", head=head)

    def _read_json(self, limit=8192):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n <= 0 or n > limit:
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def _handle(self, head=False):
        u = urlparse(self.path)
        path = u.path
        try:
            if path == "/api/push/key":
                return self._json(200, {"key": VAPID_PUBLIC_KEY, "supported": push_ready()}, head=head)
            if path == "/api/schedule":
                force = parse_qs(u.query).get("force", ["0"])[0] == "1"
                return self._json(200, build_payload(force), head=head)
            if path == "/healthz":
                return self._send(200, b"ok", "text/plain", head=head)
            if path in STATIC:
                name, ctype, cache = STATIC[path]
                f = BASE / name
                if not f.is_file():
                    return self._send(404, b"not found", "text/plain", head=head)
                raw, gz = static_cached(f)
                etag = f'W/"{int(f.stat().st_mtime)}-{len(raw)}"'
                if self.headers.get("If-None-Match") == etag:
                    return self._not_modified(etag, cache)
                return self._send(200, raw, ctype, cache, head=head, etag=etag, gz=gz)
            return self._send(404, "Не найдено".encode("utf-8"), "text/plain; charset=utf-8", head=head)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            try:
                self._send(500, b"error", "text/plain", head=head)
            except Exception:
                pass

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle(head=True)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/push/subscribe":
                data = self._read_json() or {}
                sub = data.get("subscription") or data
                if not valid_subscription(sub):
                    return self._json(400, {"ok": False, "error": "bad subscription"})
                count = add_subscription(sub)
                return self._json(200, {"ok": True, "count": count})
            if path == "/api/push/unsubscribe":
                data = self._read_json() or {}
                endpoint = data.get("endpoint")
                if isinstance(endpoint, str) and endpoint:
                    remove_subscription(endpoint)
                return self._json(200, {"ok": True})
            if path == "/api/push/test":
                data = self._read_json() or {}
                sub = data.get("subscription") or data
                if not push_ready():
                    return self._json(503, {"ok": False, "error": "push disabled"})
                if not valid_subscription(sub):
                    return self._json(400, {"ok": False, "error": "bad subscription"})
                try:
                    _send_push(sub, {"title": "Расписание · Уведомления включены",
                                     "body": "Изменения расписания придут на этот телефон.",
                                     "tag": "test", "url": "/"})
                except Exception as e:
                    code = getattr(getattr(e, "response", None), "status_code", None)
                    print(f"[push] test: {type(e).__name__}: {str(e)[:200]}")
                    return self._json(502, {"ok": False, "error": f"push {code or 'error'}"})
                return self._json(200, {"ok": True})
            if path == "/api/ask":
                data = self._read_json() or {}
                q = str(data.get("question") or "").strip()
                if not q:
                    return self._json(400, {"ok": False, "error": "empty question"})
                try:
                    import ai_schedule
                    ans, info = ai_schedule.ask_ai(
                        q,
                        schedule_text=str(data.get("schedule_text") or ""),
                        class_code=str(data.get("class_code") or ""),
                        today_str=str(data.get("today") or ""),
                    )
                except Exception:
                    return self._json(503, {"ok": False, "error": "ai unavailable"})
                if not ans:
                    code = 503 if info == "no_token" else 502
                    return self._json(code, {"ok": False, "error": info})
                return self._json(200, {"ok": True, "answer": ans, "model": info})
            return self._send(404, "Не найдено".encode("utf-8"), "text/plain; charset=utf-8")
        except Exception:
            try:
                self._json(500, {"ok": False, "error": "server error"})
            except Exception:
                pass


def watcher(interval):
    """Сам проверяет таблицу, чтобы уведомления не ждали открытия сайта."""
    while True:
        time.sleep(interval)
        try:
            refresh(force=True)
        except Exception as e:
            print(f"[watch] {type(e).__name__}: {e}")


def keepalive():
    """Бесплатный Render засыпает через 15 минут без запросов — будим сами себя."""
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(SELF_URL.rstrip("/") + "/healthz", timeout=20).read()
        except Exception:
            pass


def main():
    load_store()
    load_push()
    if not push_ready():
        print("[warn] push-уведомления выключены: нет pywebpush или VAPID-ключей")
    threading.Thread(target=refresh, daemon=True).start()
    try:
        watch_seconds = int(os.getenv("WATCH_SECONDS", "180"))
    except ValueError:
        watch_seconds = 180
    if watch_seconds > 0:
        threading.Thread(target=watcher, args=(watch_seconds,), daemon=True).start()
    if os.getenv("KEEPALIVE", "1") != "0":
        threading.Thread(target=keepalive, daemon=True).start()
    port = int(os.getenv("PORT", "8000"))
    print(f"Расписание {CLASS_CODE.upper()}: http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
