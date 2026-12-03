import importlib

import pytest
from fastapi.testclient import TestClient

import local_users
import manage_users


def test_hash_and_verify():
    h = local_users.hash_password("una-password-lunga")
    assert h.startswith("scrypt$") and "una-password-lunga" not in h
    assert local_users.verify_password("una-password-lunga", h)
    assert not local_users.verify_password("sbagliata", h)
    assert not local_users.verify_password("x", "non-un-hash")


def test_throttle_locks_after_failures():
    now = [0.0]
    t = local_users.LoginThrottle(max_failures=3, window=60, clock=lambda: now[0])
    for _ in range(3):
        assert not t.is_locked("mario")
        t.record_failure("mario")
    assert t.is_locked("mario")
    now[0] = 61
    assert not t.is_locked("mario")


def test_manage_users_cli(tmp_path, monkeypatch, capsys):
    path = tmp_path / "users.json"
    monkeypatch.setenv("AUTH_USERS_FILE", str(path))
    monkeypatch.setattr(manage_users.getpass, "getpass", lambda prompt="": "password-sicura-1")
    assert manage_users.main(["add", "Mario", "--name", "Mario Rossi"]) == 0
    assert manage_users.main(["add", "mario"]) == 1  # già esistente
    assert manage_users.main(["add", "x"]) == 1      # nome troppo corto
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert local_users.authenticate("MARIO", "password-sicura-1", str(path))["name"] == "Mario Rossi"
    assert manage_users.main(["disable", "mario"]) == 0
    assert local_users.authenticate("mario", "password-sicura-1", str(path)) is None
    assert manage_users.main(["remove", "mario"]) == 0
    assert local_users.load_users(str(path)) == {}


@pytest.fixture
def client(tmp_path, monkeypatch):
    users = tmp_path / "users.json"
    monkeypatch.setenv("AUTH_USERS_FILE", str(users))
    monkeypatch.setattr(manage_users.getpass, "getpass", lambda prompt="": "password-sicura-1")
    manage_users.main(["add", "mario", "--name", "Mario Rossi"])
    monkeypatch.setenv("TIMESHEET_DB", str(tmp_path / "rules.db"))
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    import config
    import main
    importlib.reload(config)
    importlib.reload(main)
    with TestClient(main.app, follow_redirects=False) as c:
        c.main = main
        c.users = users
        yield c
    monkeypatch.delenv("AUTH_USERS_FILE")
    importlib.reload(main)


def test_local_login_flow(client):
    assert client.get("/api/rules").status_code == 401
    page = client.get("/login").text
    assert 'name="password"' in page and "Accedi con Google" not in page
    r = client.post("/login", data={"username": "mario", "password": "sbagliata"})
    assert r.status_code == 401 and "non corretti" in r.text
    r = client.post("/login", data={"username": "Mario", "password": "password-sicura-1"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/api/rules").status_code == 200
    assert client.get("/api/me").json()["user"]["name"] == "Mario Rossi"
    client.get("/logout")
    assert client.get("/api/rules").status_code == 401


def test_lockout_after_repeated_failures(client):
    for _ in range(local_users.MAX_FAILURES):
        client.post("/login", data={"username": "mario", "password": "sbagliata"})
    r = client.post("/login", data={"username": "mario", "password": "password-sicura-1"})
    assert r.status_code == 429 and "Troppi tentativi" in r.text


def test_disabled_user_session_ends_immediately(client):
    client.post("/login", data={"username": "mario", "password": "password-sicura-1"})
    assert client.get("/api/rules").status_code == 200
    manage_users.main(["disable", "mario"])
    assert client.get("/api/rules").status_code == 401
