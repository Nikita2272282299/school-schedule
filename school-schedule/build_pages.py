"""Create a public artifact from an explicit allowlist, never from the repo root."""
import json
from pathlib import Path
import re
import shutil

import version_stamp

BOOT_ALL_RE = re.compile(r"/\*BOOT:ALL\*/.*?/\*BOOT:ALL:END\*/", re.S)

PUBLIC = ('index.html', 'config.js', 'offline-data.js', 'sheet-data.json', 'ai-schedule.json', 'sw.js', 'manifest.json',
          'icon.svg', 'icon-192.png', 'icon-512.png', 'apple-touch-icon.png',
          'assets/fonts/manrope-cyrillic-400-800-normal.woff2',
          'assets/fonts/manrope-latin-400-800-normal.woff2',
          'assets/vip-thanks.mp4',
          'assets/nalim-card.jpg',
          'assets/nalim-cutout.webp',
          'assets/nalim2-cutout.webp',
          'assets/nalim3-cutout.webp',
          'assets/nalim4-cutout.webp',
          'assets/nalim5-cutout.webp',
          'assets/sudak-cutout.webp',
          'assets/sudak2-cutout.webp',
          'assets/sudak3-cutout.webp',
          'assets/sudak4-cutout.webp',
          'assets/sudak5-cutout.webp',
          'assets/lesh-cutout.webp',
          'assets/lesh2-cutout.webp',
          'assets/lesh3-cutout.webp',
          'assets/lesh4-cutout.webp',
          'assets/lesh5-cutout.webp')
BASE = Path(__file__).resolve().parent
OUT = BASE / 'pages-dist'

if __name__ == '__main__':
    import materialize_assets
    materialize_assets.main()
    # Чистим артефакт по файлам, а не rmtree: предыдущая сборка не теряется
    # целиком, если один файл занят, и не требует прав на удаление каталога.
    OUT.mkdir(parents=True, exist_ok=True)
    for old in sorted(OUT.rglob('*'), key=lambda p: len(p.parts), reverse=True):
        if old.is_file():
            try:
                old.unlink()
            except OSError as e:
                print('не удалось удалить', old.name, e)
        elif old.is_dir():
            try:
                old.rmdir()
            except OSError:
                pass
    for name in PUBLIC:
        dst = OUT / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(BASE / name, dst)
    # Вшиваем свежий ai-schedule.json (все классы) прямо в index.html для мгновенного показа без ожидания сети.
    ai_path = BASE / 'ai-schedule.json'
    html_out = OUT / 'index.html'
    if ai_path.is_file() and html_out.is_file():
        try:
            ai_obj = json.loads(ai_path.read_text(encoding='utf-8'))
            if isinstance(ai_obj, dict) and ai_obj.get('days'):
                ai_inline = '/*BOOT:ALL*/self.SCHEDULE_AI_BOOT = ' + json.dumps(ai_obj, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/') + ';/*BOOT:ALL:END*/'
                src = html_out.read_text(encoding='utf-8')
                out_src, n = BOOT_ALL_RE.subn(lambda _: ai_inline, src, count=1)
                if n:
                    html_out.write_text(out_src, encoding='utf-8')
        except Exception as e:
            print('не удалось вшить ai-schedule.json:', e)
    (OUT / '.nojekyll').touch()
    number = version_stamp.build_number()
    if number:
        version_stamp.stamp(OUT / 'index.html', number)
        print('Версия сборки:', number)
    else:
        print('Версия сборки: оставлена из index.html (git недоступен)')
    print('Pages artifact:', OUT)
