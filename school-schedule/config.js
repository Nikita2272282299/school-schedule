/* Конфиг для GitHub Pages: фоновые Web Push и напоминания 24/7.
   Основной адрес идёт через Netlify-прокси (работает в РФ без VPN), запасной — прямой Cloudflare Worker. */
self.SCHEDULE_CONFIG = {
  apiBase: 'https://school-sched-push.netlify.app',
  apiBases: [
    'https://school-sched-push.netlify.app',
    'https://school-schedule-vip.nikitapazdnikov29-d7e.workers.dev'
  ]
};
