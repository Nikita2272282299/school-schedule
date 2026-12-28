"""AI-компилятор расписания для GitHub Actions (без тяжёлых весов в репозитории).

Как работает:
  1. Считает SHA-256 хэш сырой таблицы `rows`. Если таблица не менялась —
     переиспользует готовый `ai-schedule.json` и не тратит лимиты.
  2. Когда появляется новое расписание или правки, отправляет компактное
     представление таблицы в лёгкую нейросеть:
       - GitHub Models (`GITHUB_TOKEN` + `permissions: models: read`, по умолчанию
         `openai/gpt-4o-mini`, можно сменить через `AI_MODEL`);
       - либо любой OpenAI-совместимый endpoint (`AI_API_URL` + `AI_API_KEY`,
         например локальная Ollama / Groq / Gemini).
  3. Нейросеть сама распознаёт даты, классы, уроки и отделяет объявления/заметки
     (вроде «с 8.50 в 405 кабинете») от настоящих уроков.
  4. Результат строго валидируется; при недоступности нейросети или ошибке
     автоматически срабатывает детерминированный парсер, чтобы расписание
     никогда не сломалось.
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import app

GITHUB_MODELS_URL = "https://models.github.ai/inference/chat/completions"
DEFAULT_MODEL = "openai/gpt-4o-mini"
FALLBACK_MODELS = ("openai/gpt-4.1-mini", "openai/gpt-4o-mini")
WORKERS_AI_NEWS_URLS = (
    "https://school-sched-push.netlify.app/api/ai/pond-news",
    "https://school-schedule-vip.nikitapazdnikov29-d7e.workers.dev/api/ai/pond-news",
)

# Фразы, которые в таблице пишут в ячейке урока, но это объявление/заметка, а не урок.
NOTE_PATTERNS = (
    re.compile(r"^\s*с\s+\d{1,2}[:.]\d{2}\b", re.I),
    re.compile(r"^\s*к\s+\d{1,2}[:.]\d{2}\b", re.I),
    re.compile(r"^\s*(приходить|приходим|сбор|линейка|медосмотр|экскурси|собрание|родительск|дистант|самоподготовк|отмен[её]н|урок\s+перенес)", re.I),
    re.compile(r"\bв\s+\d{2,3}\s*каб(?:инет[еа]?)?\.?\s*$", re.I),
)

# Частые опечатки из школьных Google Таблиц, которые чиним локально и после ИИ.
TYPO_FIXES = (
    (re.compile(r"\bаргл\b", re.I), "англ"),
    (re.compile(r"\bанг\.?яз\.?", re.I), "англ"),
    (re.compile(r"\bматматик\w*", re.I), "математика"),
    (re.compile(r"\bрусскй\b", re.I), "русский"),
    (re.compile(r"\bфизкльтур\w*", re.I), "физкультура"),
    (re.compile(r"\bбиолги\w*", re.I), "биология"),
    (re.compile(r"\bинформтик\w*", re.I), "информатика"),
    (re.compile(r"\bобщство\w*", re.I), "обществознание"),
    (re.compile(r"\bгеогрфи\w*", re.I), "география"),
    (re.compile(r"\bлитертур\w*", re.I), "литература"),
    (re.compile(r"\bфизиак\b", re.I), "физика"),
)

SYSTEM_PROMPT = (
    "Ты точный ИИ-парсер школьного расписания из Google Таблиц. "
    "Твоя задача — по строкам таблицы составить чистый JSON расписания для ВСЕХ классов и ВСЕХ дней, "
    "а также придумать смешные безобидные абсурдные «новости пруда» про это расписание.\n"
    "Правила:\n"
    "1. Выведи СТРОГО валидный JSON без markdown и пояснений.\n"
    "2. Формат ответа:\n"
    '{"days":[{"date":"YYYY-MM-DD","weekday":"Понедельник","classes":{"8Г":{"notes":[],"lessons":[{"n":"1","time":"8:00-8:40","raw":"Информатика / Труд 423"}]}}}],"pond_news":["🐟 НАЛИМ НЕДОВОЛЕН 6В: У НИХ ВСЕГО 3 УРОКА!"]}\n'
    "3. НЕ выдумывай и НЕ пропускай уроки или классы. Сохраняй точные номера уроков, время, кабинеты, деление на подгруппы (/), внеурочку (в/д) и профиль/базу (П/Б). "
    "При этом ИСПРАВЛЯЙ очевидные опечатки, склеенные с номером кабинета слова, разрядку буквами и кривые сокращения "
    "(например: «аргл 319» -> «Английский 319», «англ319/308» -> «Английский 319/308», «Т Р Е Н И Н Г» -> «Тренинг», «матматика 207» -> «Математика 207», «русскй 409» -> «Русский язык 409», «физкльтура» -> «Физкультура»).\n"
    "4. Если в строке записано объявление/заметка, а не урок (например «с 8.50 в 405 кабинете», «приходить ко 2 уроку», «медосмотр», «дистант», «урок отменён»), "
    "НЕ включай его в lessons — перенеси в массив notes этого класса (с заглавной буквы, время через двоеточие).\n"
    "5. Пустые ячейки в начале и конце дня отбрасывай. Если между уроками есть окно — оставь его с raw=\"\".\n"
    "6. В поле pond_news добавь 8-10 коротких супер-бредовых, смешных и полностью безобидных заголовков ЗАГЛАВНЫМИ с эмодзи рыб (🐟, 🐠, 🐡, 🎣, 🫧) "
    "про Налима, Судака и Леща: половина про РЕАЛЬНЫЕ факты из этой таблицы (у какого класса меньше всего/больше всего уроков, кто спит до 2-3 урока, у кого два одинаковых урока подряд — например «🐟 НАЛИМ НЕДОВОЛЕН 4Г: У НИХ ВСЕГО 2 УРОКА!»), "
    "а половина — чистый абсурдный рыбный бред про школу и пруд."
)


def normalize_lesson_raw(text):
    """Чистит очевидные опечатки, разрядку буквами и склеенные с кабинетом названия уроков."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    # Убираем разрядку буквами: «Т Р Е Н И Н Г» -> «Тренинг»
    def _collapse_spaced(m):
        word = re.sub(r"\s+", "", m.group(1)).lower()
        return m.group(0)[:len(m.group(0)) - len(m.group(1))] + word.capitalize()
    s = re.sub(r"(?:^|\s)((?:[А-ЯЁа-яё]\s+){3,}[А-ЯЁа-яё])(?=\s|$)", _collapse_spaced, s)
    for pat, repl in TYPO_FIXES:
        s = pat.sub(repl, s)
    # Отделяем склеенный кабинет: «англ319/308» -> «англ 319/308»
    s = re.sub(r"([А-ЯЁа-яё])(\d{2,4}\b)", r"\1 \2", s)
    return re.sub(r"\s+", " ", s).strip()


def is_note_cell(text):
    """Определяет, является ли ячейка текстовой заметкой/объявлением, а не уроком."""
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s or app.EXAM_START_RE.search(s):
        return False
    return any(p.search(s) for p in NOTE_PATTERNS)


def normalize_note(text):
    s = re.sub(r"\s+", " ", (text or "")).strip()
    s = re.sub(r"\b(\d{1,2})\.(\d{2})\b", r"\1:\2", s)
    return (s[0].upper() + s[1:]) if s else ""


def sheet_hash(rows):
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def find_classes(rows):
    found = []
    seen = set()
    for row in rows:
        norms = [app.norm(c) for c in row]
        cls_in_row = [c for c in norms if app.CLASS_RE.match(c)]
        if len(cls_in_row) >= 3:
            for c in cls_in_row:
                up = c.upper()
                if up not in seen:
                    seen.add(up)
                    found.append(up)
    return found


def build_rules_schedule(rows, today=None):
    """Детерминированный разбор всех классов + отделение заметок от уроков."""
    today = today or app.now_perm().date()
    classes = find_classes(rows)
    days_out = {}

    for cls in classes:
        parsed_days, found = app.parse_sheet(rows, cls, today)
        if not found:
            continue
        for iso, d in parsed_days.items():
            day_entry = days_out.setdefault(
                iso,
                {"date": iso, "weekday": d["weekday"], "classes": {}},
            )
            notes = list(d.get("notes", []))
            lessons = []
            for l in d.get("lessons", []):
                raw = (l.get("raw") or "").strip()
                if raw and is_note_cell(raw):
                    note = normalize_note(raw)
                    if note and note not in notes:
                        notes.append(note)
                    continue
                lessons.append({
                    "n": str(l.get("n", "")),
                    "time": l.get("time", ""),
                    "raw": normalize_lesson_raw(raw),
                })
            while lessons and not lessons[-1]["raw"]:
                lessons.pop()
            while lessons and not lessons[0]["raw"]:
                lessons.pop(0)
            if lessons or notes:
                day_entry["classes"][cls] = {"notes": notes, "lessons": lessons}

    return {k: v for k, v in sorted(days_out.items()) if v["classes"]}


def compact_rows_for_prompt(rows, today):
    """Сжимает строки таблицы в компактный текст, чтобы уложиться в контекст слабой нейронки."""
    lines = [f"Сегодня (Пермь): {today.isoformat()}"]
    for idx, row in enumerate(rows):
        non_empty = [(i, re.sub(r"\s+", " ", str(c or "")).strip()) for i, c in enumerate(row)]
        non_empty = [(i, c) for i, c in non_empty if c]
        if not non_empty:
            continue
        joined = " | ".join(f"[{i}]{c}" for i, c in non_empty)
        lines.append(f"R{idx}: {joined}")
    return "\n".join(lines)


def _build_facts_for_pond_ai(days):
    if not days:
        return ""
    latest_iso = sorted(days.keys())[-1]
    day = days[latest_iso]
    classes = day.get("classes") or {}
    lines = [f"День: {day.get('weekday') or latest_iso} ({latest_iso}), классов в таблице: {len(classes)}"]
    exams, stats, lates, doubles, events = [], [], [], [], []
    for cls, entry in classes.items():
        ls = [l for l in (entry.get("lessons") or []) if (l.get("raw") or "").strip()]
        if not ls:
            continue
        stats.append((len(ls), cls, ls))
        seen_subj = {}
        for l in ls:
            raw = str(l.get("raw") or "").strip()
            if app.EXAM_START_RE.search(raw):
                tm = str(l.get("time") or "").strip()
                exams.append(f"{cls}: {raw}" + (f" ({tm})" if tm else ""))
            if re.search(r"спектакл|концерт|линейк|соревнован|экскурс|праздник|ёлка|елка", raw, re.I):
                events.append(f"{cls}: {raw}")
            w = re.sub(r"\d+.*$", "", raw).strip().split("/")[0].strip()
            if len(w) >= 3:
                k = w.lower()[:5]
                seen_subj[k] = (seen_subj.get(k, (0, w))[0] + 1, w)
        for cnt, w in seen_subj.values():
            if cnt >= 2:
                doubles.append(f"{cls}: {cnt}× {w}")
        fn = re.match(r"\d+", str(ls[0].get("n") or ""))
        ft = str(ls[0].get("time") or "").split("-")[0].strip()
        if fn and int(fn.group(0)) >= 2 and ft:
            lates.append(f"{cls} приходит к {ft}")
    if exams:
        lines.append("ЭКЗАМЕНЫ СЕГОДНЯ: " + "; ".join(exams[:8]))
    if events:
        lines.append("СОБЫТИЯ СЕГОДНЯ: " + "; ".join(events[:6]))
    if stats:
        stats.sort(key=lambda x: (x[0], x[1]))
        lines.append(f"Меньше всего уроков: {stats[0][1]} ({stats[0][0]}). Больше всего: {stats[-1][1]} ({stats[-1][0]}).")
        # Передаём срез по разным параллелям, чтобы новости охватывали всю школу, а не один класс.
        step = max(1, len(stats) // 6)
        sample = [f"{c} ({n} ур., старт: {ls[0].get('raw', '')})" for n, c, ls in stats[::step][:6]]
        lines.append("Примеры разных классов: " + "; ".join(sample))
    if lates:
        lines.append("Спят дольше всех: " + ", ".join(lates[:5]))
    if doubles:
        lines.append("Сдвоенные уроки: " + ", ".join(doubles[:5]))
    lines.append("Важно: пиши про РАЗНЫЕ классы школы из списка выше, не зацикливайся на одном классе.")
    return "\n".join(lines)[:1500]


def call_workers_ai_pond_news(days, today):
    """Запрашивает свежие AI-заголовки ПРУД ТВ через наш Cloudflare Workers AI (Llama 3.3 70B)."""
    if not days or os.getenv("AI_DISABLED", "").strip() in ("1", "true", "yes"):
        return None, "disabled"
    latest_iso = sorted(days.keys())[-1]
    day = days[latest_iso]
    payload = {
        "date": latest_iso,
        "weekday": day.get("weekday") or "",
        "cls": "вся школа",
        "facts": _build_facts_for_pond_ai(days),
        "fresh": True,
    }
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "school-schedule-ai/2.2"}
    last_err = "workers_ai_unreachable"
    for url in WORKERS_AI_NEWS_URLS:
        req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=22) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            news = data.get("news") if isinstance(data, dict) else None
            if data.get("ok") and isinstance(news, list) and len(news) >= 4:
                return news, f"workers-ai:{data.get('model') or 'llama-3.3-70b'}"
        except Exception as e:
            last_err = f"workers_ai:{type(e).__name__}"
    return None, last_err


def call_ai(rows, today, rules_days=None):
    """Вызывает Groq, GitHub Models или кастомный OpenAI-совместимый API, с резервом Cloudflare Workers AI."""
    if os.getenv("AI_DISABLED", "").strip() in ("1", "true", "yes"):
        return None, "disabled"

    url, token, model = _resolve_ai_endpoint()
    last_err = "no_token"
    if url and token:
        prompt_text = compact_rows_for_prompt(rows, today)
        models_to_try = [model]
        if url == GITHUB_MODELS_URL and not os.getenv("AI_MODEL", "").strip():
            for fm in FALLBACK_MODELS:
                if fm not in models_to_try:
                    models_to_try.append(fm)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json" if url == GITHUB_MODELS_URL else "application/json",
            "User-Agent": "school-schedule-ai/2.1",
        }
        if url == GITHUB_MODELS_URL:
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        if token:
            headers["Authorization"] = f"Bearer {token}"

        timeout = int(os.getenv("AI_TIMEOUT", "45"))
        for mdl in models_to_try:
            payload = {
                "model": mdl,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt_text},
                ],
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                content = body["choices"][0]["message"]["content"]
                m = re.search(r"\{[\s\S]*\}", content)
                if not m:
                    last_err = "invalid_json"
                    continue
                parsed = json.loads(m.group(0))
                return parsed, f"ai:{mdl}"
            except (urllib.error.URLError, urllib.error.HTTPError, KeyError, IndexError, ValueError, TimeoutError) as e:
                last_err = f"error:{type(e).__name__}:{e}"
                continue

    # Резерв: реальная нейросеть Cloudflare Workers AI для ПРУД ТВ + чистый детерминированный разбор уроков.
    if rules_days:
        w_news, w_src = call_workers_ai_pond_news(rules_days, today)
        if w_news:
            return {"days": rules_days, "pond_news": w_news}, w_src
    return None, last_err


def merge_and_validate(ai_data, rules_days):
    """Валидирует вывод нейросети и дополняет пропущенные классы из детерминированного парсера."""
    if not isinstance(ai_data, dict):
        return rules_days, False

    raw_days = ai_data.get("days")
    if isinstance(raw_days, dict):
        day_items = list(raw_days.values())
    elif isinstance(raw_days, list):
        day_items = raw_days
    else:
        return rules_days, False

    validated = {}
    used_ai = False
    iso_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    for d in day_items:
        if not isinstance(d, dict):
            continue
        iso = str(d.get("date") or "").strip()
        if not iso_re.match(iso):
            continue
        classes_in = d.get("classes")
        if not isinstance(classes_in, dict):
            continue

        day_classes = {}
        for raw_cls, entry in classes_in.items():
            cls = app.norm(str(raw_cls)).upper()
            if not app.CLASS_RE.match(cls.lower()):
                continue
            if not isinstance(entry, dict):
                continue
            raw_lessons = entry.get("lessons")
            if not isinstance(raw_lessons, list):
                continue

            clean_lessons = []
            notes = []
            for note in (entry.get("notes") or []):
                nt = normalize_note(str(note))
                if nt and nt not in notes:
                    notes.append(nt)

            for l in raw_lessons:
                if not isinstance(l, dict):
                    continue
                num = str(l.get("n", l.get("num", ""))).strip()
                tm = app.clean_time(str(l.get("time", ""))) or (app.BELLS.get(int(num), "") if num.isdigit() else "")
                raw = normalize_lesson_raw(l.get("raw", "") or "")
                if not raw and l.get("subject"):
                    raw = normalize_lesson_raw(str(l.get("subject")) + " " + str(l.get("room") or ""))
                if raw and is_note_cell(raw):
                    nt = normalize_note(raw)
                    if nt and nt not in notes:
                        notes.append(nt)
                    continue
                if num or tm or raw:
                    clean_lessons.append({"n": num, "time": tm, "raw": raw})

            while clean_lessons and not clean_lessons[-1]["raw"]:
                clean_lessons.pop()
            while clean_lessons and not clean_lessons[0]["raw"]:
                clean_lessons.pop(0)
            clean_lessons = app.merge_exam_lessons(clean_lessons)

            if clean_lessons or notes:
                day_classes[cls] = {"notes": notes, "lessons": clean_lessons}
                used_ai = True

        if day_classes:
            weekday = str(d.get("weekday") or "").strip()
            if not weekday and iso in rules_days:
                weekday = rules_days[iso]["weekday"]
            validated[iso] = {"date": iso, "weekday": weekday, "classes": day_classes}

    if not used_ai:
        return rules_days, False

    # Дополняем классы/дни, которые нейросеть могла пропустить или сильно обрезать, из rules_days.
    for iso, rday in rules_days.items():
        if iso not in validated:
            validated[iso] = rday
            continue
        for cls, rentry in rday["classes"].items():
            ai_entry = validated[iso]["classes"].get(cls)
            r_nonempty = sum(1 for x in rentry.get("lessons", []) if x.get("raw"))
            a_nonempty = sum(1 for x in (ai_entry or {}).get("lessons", []) if x.get("raw"))
            if not ai_entry or (r_nonempty >= 3 and a_nonempty * 2 < r_nonempty):
                validated[iso]["classes"][cls] = rentry

    return dict(sorted(validated.items())), True


def _plural_ru(n, a, b, c):
    m10, m100 = n % 10, n % 100
    if m10 == 1 and m100 != 11:
        return a
    if 2 <= m10 <= 4 and not (12 <= m100 <= 14):
        return b
    return c


def build_rules_pond_news(days):
    """Генерирует смешные безобидные новости пруда на основе реального расписания всех классов."""
    news = []
    if not days:
        return news
    latest_iso = sorted(days.keys())[-1]
    day = days[latest_iso]
    classes = day.get("classes") or {}
    stats = []
    doubles = []
    late_starts = []
    total_lessons = 0

    for cls, entry in classes.items():
        ls = [l for l in (entry.get("lessons") or []) if (l.get("raw") or "").strip()]
        if not ls:
            continue
        total_lessons += len(ls)
        stats.append((len(ls), cls, ls))
        first_n = str(ls[0].get("n") or "").strip()
        first_t = str(ls[0].get("time") or "").split("-")[0].strip()
        if first_n.isdigit() and int(first_n) >= 2 and first_t:
            late_starts.append((int(first_n), cls, first_t))
        seen = {}
        for l in ls:
            w = re.sub(r"\d+.*$", "", str(l.get("raw") or "")).strip().split("/")[0].strip()
            if len(w) >= 3:
                k = w.lower()[:5]
                seen[k] = (seen.get(k, (0, w))[0] + 1, w)
        for cnt, w in seen.values():
            if cnt >= 2:
                doubles.append((cnt, cls, w))

    if stats:
        stats.sort(key=lambda x: (x[0], x[1]))
        min_n, min_cls, _ = stats[0]
        max_n, max_cls, _ = stats[-1]
        u_min = _plural_ru(min_n, "УРОК", "УРОКА", "УРОКОВ")
        u_max = _plural_ru(max_n, "УРОК", "УРОКА", "УРОКОВ")
        news.append(f"🐟 НАЛИМ НЕДОВОЛЕН {min_cls}: У НИХ ВСЕГО {min_n} {u_min}, ПОКА ОСТАЛЬНЫЕ ПЛЫВУТ ПО ПОЛНОЙ!")
        if max_cls != min_cls and max_n > min_n:
            news.append(f"🐠 СУДАК СОЧУВСТВУЕТ {max_cls} — ЦЕЛЫХ {max_n} {u_max}, ДАЖЕ ПЛАВНИКИ УСТАЛИ!")
        if len(stats) >= 3:
            mid_n, mid_cls, _ = stats[len(stats) // 2]
            news.append(f"🐡 ЛЕЩ ПРОВЕРИЛ {mid_cls}: {mid_n} {_plural_ru(mid_n, 'УРОК', 'УРОКА', 'УРОКОВ')} — ОДОБРЕНО СОВЕТОМ ПРУДА!")
    if late_starts:
        late_starts.sort(reverse=True)
        _, l_cls, l_t = late_starts[0]
        news.append(f"🐡 ЛЕЩ ЗАВИДУЕТ {l_cls}: МОЖНО СПАТЬ НА ДНЕ ДО {l_t}!")
    if doubles:
        doubles.sort(reverse=True)
        d_cnt, d_cls, d_subj = doubles[0]
        news.append(f"🐟 СЕНСАЦИЯ: У {d_cls} СРАЗУ {d_cnt}× «{d_subj.upper()}» — НАЛИМ В ШОКЕ!")
    if total_lessons:
        wd = (day.get("weekday") or "СЕГОДНЯ").upper()
        news.append(f"🎣 {wd}: В ШКОЛЕ {total_lessons} УРОКОВ НА ВСЕХ — КЛЁВ ПЯТЁРОК РЕКОРДНЫЙ!")
    seed_int = int(hashlib.sha256((latest_iso + str(total_lessons)).encode("utf-8")).hexdigest()[:8], 16)
    actors = ("НАЛИМ", "СУДАК", "ЛЕЩ", "ДЕДУШКА-НАЛИМ", "СОВЕТ ПРУДА", "ПРОФЕССОР НАЛИМ")
    verbs = ("ПОДПИСАЛ УКАЗ ПРО", "ТАЙНО ИЗОБРЁЛ", "СДАЛ НА 5+", "ОДОБРИЛ ПЛАВНИКОМ", "ОБМЕНЯЛ НА СУХАРИКИ", "ПРОВЕРИЛ ЧЕРЕЗ ЖАБРЫ")
    objs = ("ВЕЧНУЮ ПЕРЕМЕНУ", "WI-FI ИЗ ВОДОРОСЛЕЙ", "ПОРТАЛ В СТОЛОВУЮ", "КОНТРОЛЬНУЮ ПО БУЛЬКАНЬЮ", "ТУРБО-ЗВОНОК", "НАЛОГ В ВИДЕ БУТЕРБРОДОВ")
    twists = ("КЛЁВ ВЫРОС НА 200%", "СУДАКИ В ЛЁГКОМ ШОКЕ", "ЛЕЩИ АПЛОДИРУЮТ ПЛАВНИКАМИ", "ДАЖЕ ЗВОНОК РАСТЕРЯЛСЯ", "ОДОБРЕНО БЕЗ ВОПРОСОВ", "КОРЯГА В ВОСТОРГЕ")
    for k in range(4):
        s = seed_int + k * 7919
        a = actors[s % len(actors)]
        v = verbs[(s // 7) % len(verbs)]
        o = objs[(s // 43) % len(objs)]
        tw = twists[(s // 257) % len(twists)]
        em = ("🐟", "🐠", "🐡", "🫧")[k % 4]
        news.append(f"{em} СРОЧНО: {a} {v} {o} — {tw}!")
    return news


def extract_pond_news(ai_data, days):
    """Собирает новости пруда от ИИ; шаблоны использует только если ИИ не вернул достаточно заголовков."""
    out = []
    if isinstance(ai_data, dict) and isinstance(ai_data.get("pond_news"), list):
        for item in ai_data["pond_news"]:
            s = re.sub(r"\s+", " ", str(item or "")).strip(" ,;")
            if 10 <= len(s) <= 170 and s not in out:
                out.append(s)
    if len(out) >= 5:
        return out[:14]
    for item in build_rules_pond_news(days):
        if item not in out:
            out.append(item)
    return out[:16]


def compile_schedule(rows, out_path, today=None, force=False):
    """Компилирует расписание из rows и записывает ai-schedule.json. Возвращает итоговый dict."""
    out_path = Path(out_path)
    today = today or app.now_perm().date()
    h = sheet_hash(rows)

    if not force and out_path.is_file():
        try:
            existing = json.loads(out_path.read_text(encoding="utf-8"))
            if existing.get("sheet_hash") == h and existing.get("days") and existing.get("pond_news"):
                print(f"[ai] Таблица не изменилась (hash {h[:8]}), использую кэш {out_path.name}")
                return existing
        except Exception:
            pass

    rules_days = build_rules_schedule(rows, today)
    ai_raw, ai_source = call_ai(rows, today, rules_days=rules_days)

    if ai_raw is not None:
        days, ok = merge_and_validate(ai_raw, rules_days)
        source = ai_source if ok else f"rules (fallback: invalid AI output)"
    else:
        days = rules_days
        source = f"rules ({ai_source})"

    result = {
        "updated": int(time.time()),
        "sheet_hash": h,
        "source": source,
        "days": days,
        "pond_news": extract_pond_news(ai_raw, days),
    }
    out_path.write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"[ai] Скомпилирован {out_path.name}: дней={len(days)}, источник={source}")
    return result


ASK_SYSTEM_PROMPT = (
    "Ты дружелюбный ИИ-помощник школьного расписания. Отвечай на русском языке, кратко и по делу.\n"
    "Используй ТОЛЬКО переданные данные расписания — не выдумывай уроки, классы и кабинеты.\n"
    "Если спрашивает учитель (по предмету или кабинету) — просматривай ВСЕ классы и группируй по кабинетам/времени, если их несколько.\n"
    "Если запрошенного дня (например, завтра) ещё нет в расписании — прямо скажи об этом и при необходимости приведи данные за последний доступный день."
)


def _resolve_ai_endpoint():
    api_url = os.getenv("AI_API_URL", "").strip()
    api_key = os.getenv("AI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    model = os.getenv("AI_MODEL", "").strip()

    if api_url:
        return api_url, (api_key or groq_key or gh_token), (model or DEFAULT_MODEL)
    if groq_key:
        return "https://api.groq.com/openai/v1/chat/completions", groq_key, (model or "llama-3.1-8b-instant")
    if api_key or gh_token:
        return GITHUB_MODELS_URL, (api_key or gh_token), (model or DEFAULT_MODEL)
    return "", "", ""


def ask_ai(question, schedule_text="", class_code="", today_str=""):
    """Отвечает на свободный вопрос пользователя по расписанию через реальную нейросеть."""
    q = re.sub(r"\s+", " ", str(question or "")).strip()[:600]
    if not q:
        return None, "empty"
    url, token, model = _resolve_ai_endpoint()
    if not url or not token:
        return None, "no_token"

    ctx_parts = []
    if today_str:
        ctx_parts.append(f"Сейчас: {today_str}")
    if class_code:
        ctx_parts.append(f"Выбранный класс пользователя: {class_code}")
    if schedule_text:
        ctx_parts.append("Расписание:\n" + str(schedule_text)[:24000])
    user_msg = "\n\n".join(ctx_parts) + f"\n\nВопрос: {q}"

    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 700,
        "messages": [
            {"role": "system", "content": ASK_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "school-schedule-ai/1.0",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    timeout = int(os.getenv("AI_TIMEOUT", "25"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        ans = (body["choices"][0]["message"]["content"] or "").strip()
        if not ans:
            return None, "empty_answer"
        return ans, model
    except (urllib.error.URLError, urllib.error.HTTPError, KeyError, IndexError, ValueError, TimeoutError) as e:
        return None, f"error:{type(e).__name__}"
