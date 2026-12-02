"""Private bootstrap, persistent random sessions and admin password verification."""
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

from .errors import AuthorizationError, ConflictError, ControlError, ValidationError
from .persistence import atomic_json, atomic_write, locked


class ForbiddenError(ControlError):
    status_code = 403


class AuthStore:
    def __init__(self, state_dir, config):
        self.state_dir = Path(state_dir).absolute()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config = config
        self.auth_path = self.state_dir / 'auth.json'
        self.bootstrap_path = self.state_dir / 'bootstrap.token'
        self.session_path = self.state_dir / 'session.secret'
        self.lock_path = self.state_dir / '.auth.lock'
        with locked(self.lock_path):
            if not self.session_path.exists():
                atomic_write(self.session_path, secrets.token_hex(48) + '\n')
            self.session_secret = self._read_private(self.session_path).strip()
            if len(self.session_secret) < 64:
                raise ValidationError('session.secret 无效，拒绝启动弱会话密钥')
            if self.setup_required() and not self.bootstrap_path.exists():
                atomic_write(self.bootstrap_path, secrets.token_urlsafe(40) + '\n')

    def _read_private(self, path):
        if path.is_symlink():
            raise ValidationError('私有认证文件不能是符号链接')
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'r', encoding='utf-8', closefd=False) as handle:
                return handle.read(16384)
        finally:
            os.close(fd)

    def _legacy_password(self):
        value = self.config.read().get('web_login_secret')
        return str(value) if value not in (None, '') else None

    def _auth_data(self):
        if not self.auth_path.exists():
            return None
        try:
            result = json.loads(self._read_private(self.auth_path))
            if not isinstance(result, dict) or not isinstance(result.get('password_hash'), str):
                raise ValueError('invalid auth data')
            return result
        except (ValueError, OSError) as exc:
            raise ValidationError('私有认证数据无效；不会回退到开放注册') from exc

    def setup_required(self):
        return self._legacy_password() is None and self._auth_data() is None

    def fingerprint(self):
        legacy = self._legacy_password()
        auth = self._auth_data() if legacy is None else None
        credential = 'legacy:' + legacy if legacy is not None else 'hash:' + (auth or {}).get('password_hash', '')
        return hmac.new(self.session_secret.encode('utf-8'), credential.encode('utf-8'), hashlib.sha256).hexdigest()

    def setup(self, token, password):
        if not isinstance(password, str) or not 12 <= len(password) <= 1024 or not password.strip():
            raise ValidationError('新密码需为 12..1024 个字符')
        if not isinstance(token, str):
            raise ForbiddenError('无效私有初始化令牌')
        with locked(self.lock_path):
            if not self.setup_required():
                raise ConflictError('管理员已配置，禁止重新初始化')
            expected = self._read_private(self.bootstrap_path).strip()
            if not hmac.compare_digest(expected.encode('utf-8'), token.strip().encode('utf-8')):
                raise ForbiddenError('无效私有初始化令牌')
            salt, rounds = secrets.token_hex(20), 600000
            digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('ascii'), rounds).hex()
            atomic_json(self.auth_path, {'password_hash': 'pbkdf2_sha256${}${}${}'.format(rounds, salt, digest)})
            self.bootstrap_path.unlink()

    def login(self, password):
        if not isinstance(password, str) or len(password) > 1024:
            raise AuthorizationError('密码错误')
        legacy = self._legacy_password()
        if legacy is not None:
            matched = hmac.compare_digest(legacy.encode('utf-8'), password.encode('utf-8'))
        else:
            auth = self._auth_data()
            matched = False
            if auth:
                try:
                    algorithm, rounds, salt, expected = auth['password_hash'].split('$')
                    if algorithm != 'pbkdf2_sha256' or not 100000 <= int(rounds) <= 2000000:
                        raise ValueError('invalid hash')
                    value = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('ascii'), int(rounds)).hex()
                    matched = hmac.compare_digest(value, expected)
                except ValueError as exc:
                    raise ValidationError('认证数据无效') from exc
        if not matched:
            raise AuthorizationError('密码错误')
        return self.fingerprint()
