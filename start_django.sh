#!/bin/bash
cd /var/www/sv_house_bot
PYTHONUNBUFFERED=1 nohup venv/bin/python manage.py runserver 0.0.0.0:8000 > django.log 2>&1 &
