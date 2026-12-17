/* Встроенная офлайн-копия расписания 8Г.
   Обновляется при каждой успешной загрузке с API (в localStorage) и в репозитории
   скриптом refresh_snapshot.py. Файл нужен, чтобы сайт показывал расписание
   даже при первом запуске без интернета, в том числе с file://. */
self.SCHEDULE_SNAPSHOT = {
  "class": "8Г",
  "ok": true,
  "error": "",
  "updated": 1797497522,
  "sheet_url": "https://docs.google.com/spreadsheets/d/1OtsY3sw2MqQXUg9FA0GXNbYboSwTw33og-rAn9CofOE/edit",
  "days": [
    {
      "date": "2026-12-17",
      "weekday": "Четверг",
      "lessons": [
        {
          "n": 1,
          "time": "8:00-8:40",
          "subject": "",
          "room": "",
          "raw": ""
        },
        {
          "n": "2–4",
          "time": "9:00-11:20",
          "subject": "Экзамен по русскому языку",
          "room": "409",
          "raw": "Экзамен по русскому языку каб. 409"
        }
      ],
      "first": 0,
      "changed": 0
    }
  ],
  "saved_at": 1797497522
};
