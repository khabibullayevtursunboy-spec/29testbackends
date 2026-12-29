#!/usr/bin/env bash
set -o errexit
apt-get update -qq && apt-get install -y -qq --no-install-recommends libreoffice-writer && rm -rf /var/lib/apt/lists/*
pip install -r requirements.txt
python manage.py collectstatic --no-input
python manage.py migrate
python manage.py shell -c "from school.views import bootstrap_data; bootstrap_data()"
