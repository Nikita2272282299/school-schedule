/* Встроенная офлайн-копия расписания 8Г.
   Обновляется при каждой успешной загрузке с API (в localStorage) и в репозитории
   скриптом refresh_snapshot.py. Файл нужен, чтобы сайт показывал расписание
   даже при первом запуске без интернета, в том числе с file://. */
self.SCHEDULE_SNAPSHOT = {
  "class": "8Г",
  "ok": true,
  "error": "",
  "updated": 1795978530,
  "sheet_url": "https://docs.google.com/spreadsheets/d/1OtsY3sw2MqQXUg9FA0GXNbYboSwTw33og-rAn9CofOE/edit",
  "days": [
    {
      "date": "2026-11-30",
      "weekday": "Понедельник",
      "lessons": [
        {
          "n": 1,
          "time": "8:00-8:40",
          "subject": "химия",
          "room": "205",
          "raw": "химия 205"
        },
        {
          "n": 2,
          "time": "8:50-9:30",
          "subject": "алгебр",
          "room": "409",
          "raw": "алгебр 409"
        },
        {
          "n": 3,
          "time": "9:45-10:25",
          "subject": "РоВ",
          "room": "323",
          "raw": "РоВ    323"
        },
        {
          "n": 4,
          "time": "10:40-11:20",
          "subject": "англ",
          "room": "319/307",
          "raw": "англ319/307"
        },
        {
          "n": 5,
          "time": "11:35-12:15",
          "subject": "алгебра",
          "room": "117",
          "raw": "алгебра 117"
        },
        {
          "n": 6,
          "time": "12:25-13:05",
          "subject": "русск",
          "room": "409",
          "raw": "русск 409"
        }
      ],
      "first": 0,
      "changed": 0
    }
  ],
  "saved_at": 1795978530
};
