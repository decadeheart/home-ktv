#!/bin/zsh
set -e
cd "${0:A:h}"
if [[ ! -x .venv/bin/python ]]; then
  /usr/bin/python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import aiohttp' >/dev/null 2>&1; then
  .venv/bin/python -m pip install -r requirements.txt
fi
if [[ $# -eq 0 ]]; then
  if .venv/bin/python - <<'PY'
import json, sys, urllib.request, webbrowser
try:
    with urllib.request.urlopen('http://127.0.0.1:8765/api/state', timeout=1) as response:
        state = json.load(response)
    if state.get('type') != 'state' or 'serverSessionId' not in state or 'lyrics' not in state:
        sys.exit(1)
except Exception:
    sys.exit(1)
print('歌词服务已经运行，正在打开页面。')
webbrowser.open('http://127.0.0.1:8765')
PY
  then
    exit 0
  fi
fi
exec .venv/bin/python -m ktv_sync --open-browser "$@"
