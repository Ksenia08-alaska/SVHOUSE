#!/bin/bash
cd /var/www/sv_house_bot
PYTHONUNBUFFERED=1 venv/bin/gunicorn backend.asgi:application \
    -k uvicorn.workers.UvicornWorker \
    --bind 0.0.0.0:8000 \
    --workers 3 \
    --timeout 320 \
    > django.log 2>&1 &
