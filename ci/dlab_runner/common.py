"""Shared helpers for the Daily Signals repository runner (stdlib only, Python 3.9+)."""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / 'ci'
WORK = ROOT / 'target' / 'dlab'
DEFINITIONS = CI / 'java-targets.json'
INVENTORY_VERSION = 1
RUNNER_SOURCES = ('ci/test-driver', 'ci/java-targets.json', 'ci/dlab_runner', 'ci/java/pom.xml', 'ci/java/src')


class RunnerError(Exception):
    """A contract, provisioning or runner failure (reported as status 'error')."""


def log(message):
    print(f'[test-driver] {message}', file=sys.stderr, flush=True)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def millis(started):
    return int(round((time.monotonic() - started) * 1000))


def digest(record):
    """The canonical digest Decision Lab uses for inventories and plans."""
    return hashlib.sha256(json.dumps(record, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def sha256_file(path):
    hasher = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            hasher.update(block)
    return hasher.hexdigest()


def tree_digest(root):
    """Hash every file below root by relative path and content; None when root is missing."""
    root = Path(root)
    if not root.is_dir():
        return None
    hasher = hashlib.sha256()
    for path in sorted(p for p in root.rglob('*') if p.is_file()):
        hasher.update(str(path.relative_to(root)).encode() + b'\0' + sha256_file(path).encode() + b'\n')
    return hasher.hexdigest()


def read_json(path):
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def git(*args, cwd=ROOT, check=True):
    completed = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True)
    if check and completed.returncode != 0:
        raise RunnerError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout


def resolve_commit(revision):
    return git('rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}').strip()


def head_commit():
    return resolve_commit('HEAD')


def repository_id():
    """owner/name of the checkout's origin, overridable with DLAB_REPOSITORY_ID for forks or mirrors."""
    configured = os.environ.get('DLAB_REPOSITORY_ID')
    if configured:
        return configured
    url = git('config', '--get', 'remote.origin.url', check=False).strip()
    match = re.search(r'[:/]([^/:]+/[^/]+?)(?:\.git)?/?$', url)
    if not match:
        raise RunnerError('cannot derive repositoryId from remote.origin.url; set DLAB_REPOSITORY_ID')
    return match.group(1)


def runner_digest():
    """Identifies the runner definitions; part of the inventory so plans bind to the runner that made them."""
    hasher = hashlib.sha256()
    for relative in RUNNER_SOURCES:
        path = ROOT / relative
        files = [path] if path.is_file() else sorted(p for p in path.rglob('*') if p.is_file() and '__pycache__' not in p.parts
                                                     and 'target' not in p.relative_to(path).parts)
        for file in files:
            hasher.update(str(file.relative_to(ROOT)).encode() + b'\0' + sha256_file(file).encode() + b'\n')
    return hasher.hexdigest()


def definitions():
    return read_json(DEFINITIONS)


def safe_name(value):
    return re.sub(r'[^A-Za-z0-9._-]+', '_', value)[:180]


def run_logged(command, log_path, *, cwd=ROOT, env=None, secrets=()):
    """Run a command with stdout and stderr appended to log_path; returns (exit code, duration ms)."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    shown = ' '.join(command)
    for secret in secrets:
        if secret:
            shown = shown.replace(secret, '***')
    started = time.monotonic()
    with open(log_path, 'a', encoding='utf-8') as handle:
        handle.write(f'$ {shown}\n')
        handle.flush()
        try:
            completed = subprocess.run(command, cwd=cwd, env=env, stdout=handle, stderr=subprocess.STDOUT)
            code = completed.returncode
        except OSError as error:
            handle.write(f'cannot start command: {error}\n')
            code = 127
        handle.write(f'# exit {code}\n')
    return code, millis(started)
