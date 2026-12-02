"""Atomic local persistence and recursive credential redaction."""
import contextlib
import fcntl
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

MASK = '********'
_SECRET = re.compile(r'(?:password|passwd|pwd|secret|token|api_hash|credential|private_key|'
                     r'access_key|session_string|session_key|authorization|cookie)', re.I)


def is_secret(key):
    return bool(_SECRET.search(str(key))) or str(key).lower() in ('key', 'session', 'api_key')


def blank_secret(value):
    return value is None or value == '' or (isinstance(value, str) and
        (value == '[REDACTED]' or bool(re.fullmatch(r'[\s*•●]+', value))))


def plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def redact(value: Any, path='', configured=None) -> Any:
    configured = [] if configured is None else configured
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            name = '{}.{}'.format(path, key) if path else str(key)
            if is_secret(key):
                if item not in (None, '', {}, []):
                    configured.append(name)
                    result[key] = MASK
                else:
                    result[key] = ''
            else:
                result[key] = redact(item, name, configured)
        return result
    if isinstance(value, list):
        return [redact(v, '{}.{}'.format(path, i), configured) for i, v in enumerate(value)]
    return plain(value)


def secret_values(value, _secret_context=False):
    """Collect scalar secrets, inheriting secret-key context through containers."""
    result = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            result.extend(secret_values(item, _secret_context or is_secret(key)))
    elif isinstance(value, list):
        for item in value:
            result.extend(secret_values(item, _secret_context))
    elif _secret_context and isinstance(value, (str, int)) and not isinstance(value, bool) and value:
        result.append(str(value))
    return result


def sanitize(message, secrets=()):
    text = str(message)
    for secret in sorted((str(s) for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, MASK)
    text = re.sub(r'(?i)((?:password|passwd|secret|token|api_hash|api_key|authorization|session_string)'
                  r'[\w-]*[\s\"\x27]*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|\x27(?:\\.|[^\x27\\])*\x27|[^\s,;}\]]+)',
                  r'\1' + MASK, text)
    text = re.sub(r'\b\d{5,}:[A-Za-z0-9_-]{25,}\b', MASK, text)
    text = re.sub(r'(?i)(https?://)[^\s/@:]+:[^\s/@]+@', r'\1' + MASK + '@', text)
    return text[:8000]


@contextlib.contextmanager
def locked(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def atomic_write(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError('拒绝覆盖符号链接')
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data.encode('utf-8') if isinstance(data, str) else data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, str(path))
        dir_fd = os.open(str(path.parent), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def atomic_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + '\n')
