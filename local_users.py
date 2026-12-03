"""Utenti locali (nome utente + password) per l'accesso al portale.

Le password sono salvate solo come hash scrypt con sale casuale. Il file utenti
(default `users.json`, non versionato) si gestisce con `manage_users.py`.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 2 ** 14, 8, 1, 32
MIN_PASSWORD_LENGTH = 10
MAX_FAILURES = 5              # tentativi errati consentiti...
LOCKOUT_SECONDS = 15 * 60     # ...nell'arco di 15 minuti, poi blocco


def users_file_path():
    return os.environ.get("AUTH_USERS_FILE", "users.json")


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R,
                            p=SCRYPT_P, dklen=SCRYPT_DKLEN)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password, stored):
    try:
        algo, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r),
                                p=int(p), dklen=len(expected))
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


# Hash fittizio: con utenti inesistenti il tempo di risposta resta uguale
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def load_users(path=None):
    path = path or users_file_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        users = data.get("users", {}) if isinstance(data, dict) else {}
        return {str(k).lower(): v for k, v in users.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        return {}


def save_users(users, path=None):
    path = path or users_file_path()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"users": users}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


class LoginThrottle:
    """Blocca un nome utente dopo troppi tentativi errati ravvicinati."""

    def __init__(self, max_failures=MAX_FAILURES, window=LOCKOUT_SECONDS, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.clock = clock
        self.failures = {}
        self.lock = threading.Lock()

    def _recent(self, key):
        now = self.clock()
        recent = [t for t in self.failures.get(key, []) if now - t < self.window]
        self.failures[key] = recent
        return recent

    def is_locked(self, key):
        with self.lock:
            return len(self._recent(key)) >= self.max_failures

    def record_failure(self, key):
        with self.lock:
            self._recent(key).append(self.clock())

    def reset(self, key):
        with self.lock:
            self.failures.pop(key, None)


def authenticate(username, password, path=None):
    """Ritorna i dati dell'utente se le credenziali sono corrette, altrimenti None."""
    username = (username or "").strip().lower()
    user = load_users(path).get(username)
    stored = user.get("password", "") if user else _DUMMY_HASH
    ok = verify_password(password or "", stored)
    if not user or not ok or user.get("disabled"):
        return None
    return {"username": username, "name": user.get("name") or username}
