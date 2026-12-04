"""Inspect Git filenames/history only. Never read any .env content."""
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)


def sensitive(name):
    parts = Path(name).parts
    return any((p == '.env' or p.startswith('.env.')) and p != '.env.example' for p in parts)


if git('rev-parse', '--show-toplevel').returncode:
    print('git_history_check=unavailable_no_repository')
    sys.exit(2)
tracked = git('ls-files')
history = git('log', '--all', '--name-only', '--format=')
if tracked.returncode or history.returncode:
    print('git_history_check=unavailable')
    sys.exit(2)
current = sum(sensitive(p) for p in tracked.stdout.splitlines())
old = sum(sensitive(p) for p in history.stdout.splitlines())
print(f'env_tracked_count={current} env_history_count={old}')
if current or old:
    print('git_history_check=exposure_suspected_rotate_bot_token_and_api_key')
    sys.exit(1)
print('git_history_check=no_env_file_in_available_refs')
print('remote_public_history_check=manual_required')
