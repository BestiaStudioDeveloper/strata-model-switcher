#!/bin/bash
# Wrapper for strata-switcher: sets LAN env vars explicitly
export BIND_HOST=0.0.0.0
export UI_NO_AUTH=1
exec /usr/bin/python3 /home/david/ai/engine/Scream-P100/web_switcher.py
