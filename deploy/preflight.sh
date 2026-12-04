#!/usr/bin/env bash
# Read-only deployment host checks. Never source/read the env or private label contents.
set -u
set +x
failed=0
ROOT=/opt/demo-translator
PYTHON=/opt/demo-translator/.venv/bin/python
ENV_FILE=/etc/demo-translator.env
UNIT=/etc/systemd/system/demo-translator.service

check() {
    local label=$1
    shift
    if "$@" >/dev/null 2>&1; then
        printf '[PASS] %s\n' "$label"
    else
        printf '[FAIL] %s\n' "$label"
        failed=1
    fi
}

as_worker() {
    if [[ $(id -un) == demo-translator ]]; then
        "$@"
    elif [[ $(id -u) == 0 ]]; then
        runuser -u demo-translator -- "$@"
    else
        return 1
    fi
}

env_permissions() {
    [[ -f "$ENV_FILE" && ! -L "$ENV_FILE" ]] || return 1
    local mode owner
    mode=$(stat -c '%a' "$ENV_FILE") || return 1
    owner=$(stat -c '%u' "$ENV_FILE") || return 1
    [[ "$owner" == 0 && $((8#$mode & 077)) == 0 ]]
}

service_paths() {
    [[ $(grep -c '^EnvironmentFile=' "$UNIT") == 1 ]] &&
    grep -Fxq 'EnvironmentFile=/etc/demo-translator.env' "$UNIT" &&
    [[ $(grep -c '^ExecStart=' "$UNIT") == 1 ]] &&
    grep -Fxq 'ExecStart=/opt/demo-translator/.venv/bin/python /opt/demo-translator/app.py' "$UNIT"
}

check 'demo-translator user' id demo-translator
check 'application file' test -f "$ROOT/app.py"
check 'application readable' as_worker test -r "$ROOT/app.py"
check 'python executable' as_worker test -x "$PYTHON"
check 'env file' test -f "$ENV_FILE"
check 'env permissions (root-owned, owner-only)' env_permissions
check 'private labels file' as_worker test -f "$ROOT/private/emoji_labels.json"
check 'private labels' as_worker test -r "$ROOT/private/emoji_labels.json"
check 'data directory' test -d "$ROOT/data"
check 'data directory writable' as_worker test -w "$ROOT/data"
check 'data directory searchable' as_worker test -x "$ROOT/data"
check 'systemd service file' test -f "$UNIT"
check 'systemd service paths' service_paths

# Compile in memory and import without .pyc writes; main()/polling is not invoked.
check 'python import and compile' as_worker "$PYTHON" -B -c '
import sys
from pathlib import Path
root = Path("/opt/demo-translator")
compile((root / "app.py").read_text(), str(root / "app.py"), "exec")
sys.path.insert(0, str(root))
import app
'
check 'python environment (pip check)' as_worker "$PYTHON" -B -m pip check
check 'systemd service verification' systemd-analyze verify "$UNIT"
if [[ "$failed" == 0 ]]; then
    printf 'Preflight PASSED\n'
else
    printf 'Preflight FAILED\n'
fi
exit "$failed"
