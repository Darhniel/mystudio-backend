#!/usr/bin/env bash
# Render build script (free web service has no pre-deploy command or shell).
# Environment variables from the Render service are available during build.
set -o errexit

pip install --upgrade pip
pip install -r requirements.txt

# Free Render services have no pre-deploy step or shell, so migrations run
# during the build before the new version is released.
python manage.py migrate --noinput --settings=config.settings.production
python manage.py collectstatic --noinput --settings=config.settings.production
