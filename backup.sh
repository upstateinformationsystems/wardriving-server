#!/bin/bash
# Wrapper around backup.py so the systemd unit can call one command.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$HERE/.venv/bin/python" "$HERE/backup.py"
