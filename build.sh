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
python manage.py migrate
python manage.py shell -c "from school.views import bootstrap_data; bootstrap_data()"
