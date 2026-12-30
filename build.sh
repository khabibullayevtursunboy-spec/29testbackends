#!/usr/bin/env bash
set -o errexit
# LibreOffice ixtiyoriy (.doc konvertatsiya uchun); mavjud bo'lmasa deploy to'xtamasin
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq || true
  apt-get install -y -qq --no-install-recommends libreoffice-writer || true
  rm -rf /var/lib/apt/lists/* || true
fi
pip install -r requirements.txt
python manage.py collectstatic --no-input
# Concurrent deploy larda migrate bir vaqtda ishlamasligi uchun Postgres advisory lock
python manage.py shell -c "
from django.db import connection
from django.core.management import call_command
with connection.cursor() as c:
    c.execute('SELECT pg_advisory_lock(73910293)')
    try:
        call_command('migrate', '--noinput')
    finally:
        c.execute('SELECT pg_advisory_unlock(73910293)')
"
python manage.py shell -c "from school.views import bootstrap_data; bootstrap_data()"
