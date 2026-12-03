import importlib

import pytest
from fastapi.testclient import TestClient

from auth import AuthSettings

ENV = {
    "GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com",
    "GOOGLE_CLIENT_SECRET": "test-secret",
    "AUTH_ALLOWED_DOMAINS": "azienda.it",
    "AUTH_ALLOWED_EMAILS": "ospite@gmail.com",
    "SESSION_SECRET": "x" * 40,
    "PUBLIC_BASE_URL": "http://testserver",
}


def test_auth_disabled_without_credentials():
    assert AuthSettings({}).enabled is False


@pytest.mark.parametrize("userinfo,allowed", [
    ({"email": "mario@azienda.it", "email_verified": True, "hd": "azienda.it"}, True),
    ({"email": "MARIO@AZIENDA.IT", "email_verified": True, "hd": "AZIENDA.IT"}, True),
    ({"email": "ospite@gmail.com", "email_verified": True}, True),
    # email del dominio ma senza 'hd': non è un account Workspace dell'azienda
    ({"email": "finto@azienda.it", "email_verified": True}, False),
    ({"email": "mario@azienda.it", "email_verified": False, "hd": "azienda.it"}, False),
    ({"email": "altro@altra.it", "email_verified": True, "hd": "altra.it"}, False),
    ({}, False),
])
def test_is_allowed(userinfo, allowed):
    assert AuthSettings(ENV).is_allowed(userinfo) is allowed


@pytest.fixture
def client(tmp_path, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("TIMESHEET_DB", str(tmp_path / "rules.db"))
    import config
    import main
    importlib.reload(config)
    importlib.reload(main)
    with TestClient(main.app, follow_redirects=False) as c:
        c.main = main
        yield c
    for k in ENV:
        monkeypatch.delenv(k)
    importlib.reload(main)


def test_protected_without_login(client):
    assert client.get("/api/rules").status_code == 401
    r = client.get("/")
    assert r.status_code in (302, 307) and r.headers["location"] == "/login"
    assert client.get("/login").status_code == 200
    assert client.get("/logo.png").status_code == 200
    assert client.get("/api/me").json() == {"auth_enabled": True, "user": None}
    assert client.get("/docs").status_code in (302, 307, 404)


def test_login_redirects_to_google(client):
    r = client.get("/auth/login")
    assert r.status_code in (302, 307)
    loc = r.headers["location"]
    assert loc.startswith("https://accounts.google.com/")
    assert "redirect_uri=http%3A%2F%2Ftestserver%2Fauth%2Fcallback" in loc


def _login_as(client, monkeypatch, userinfo):
    async def authorize_access_token(request):
        return {"userinfo": userinfo}
    monkeypatch.setattr(client.main.auth_router.oauth.google, "authorize_access_token", authorize_access_token)
    return client.get("/auth/callback")


def test_allowed_user_gets_access_and_logout(client, monkeypatch):
    r = _login_as(client, monkeypatch, {"email": "mario@azienda.it", "email_verified": True,
                                        "hd": "azienda.it", "name": "Mario Rossi"})
    assert r.headers["location"] == "/"
    assert client.get("/api/rules").status_code == 200
    assert client.get("/api/me").json()["user"]["name"] == "Mario Rossi"
    assert client.get("/").status_code == 200
    client.get("/logout")
    assert client.get("/api/rules").status_code == 401


def test_denied_user(client, monkeypatch):
    r = _login_as(client, monkeypatch, {"email": "intruso@gmail.com", "email_verified": True})
    assert r.headers["location"] == "/login?error=denied"
    assert client.get("/api/rules").status_code == 401
    assert "non è autorizzato" in client.get("/login?error=denied").text
