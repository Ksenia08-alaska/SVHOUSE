#!/bin/bash
cd /var/www/sv_house_bot
PYTHONUNBUFFERED=1 nohup venv/bin/python -u manage.py run_bot > bot.log 2>&1 &
