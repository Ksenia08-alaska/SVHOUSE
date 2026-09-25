#!/bin/bash
cd /var/www/sv_house_bot
PYTHONUNBUFFERED=1 xvfb-run --server-args="-screen 0 1280x800x24" venv/bin/uvicorn api.routes:app --host 0.0.0.0 --port 8001 > search.log 2>&1 &
