#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

python -m pip install -r requirements.txt
./scripts/build-css.sh
python manage.py collectstatic --noinput
python manage.py migrate --noinput
