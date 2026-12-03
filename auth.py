"""Autenticazione del portale.

Due metodi, attivabili anche insieme:
- utenti locali (nome utente + password, file `users.json` gestito con
  manage_users.py): attivi se il file utenti esiste o AUTH_LOCAL=1;
- account Google (OpenID Connect): attivo se GOOGLE_CLIENT_ID e
  GOOGLE_CLIENT_SECRET sono configurati. Accesso consentito agli account dei
  domini Google Workspace in AUTH_ALLOWED_DOMAINS e alle email in AUTH_ALLOWED_EMAILS.

La sessione è un cookie firmato (SESSION_SECRET) che contiene solo email,
nome e foto dell'utente.
"""
import asyncio
import html
import os
import secrets

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import local_users

GOOGLE_DISCOVERY_URL = "https://accounts.google.com/.well-known/openid-configuration"

# Percorsi raggiungibili senza login
PUBLIC_PATHS = {"/login", "/auth/login", "/auth/callback", "/logout", "/logo.png", "/favicon.ico"}


class AuthSettings:
    def __init__(self, env=None):
        env = env if env is not None else os.environ
        self.client_id = env.get("GOOGLE_CLIENT_ID", "").strip()
        self.client_secret = env.get("GOOGLE_CLIENT_SECRET", "").strip()
        self.google_enabled = bool(self.client_id and self.client_secret)
        self.users_file = env.get("AUTH_USERS_FILE", "users.json")
        self.local_enabled = (env.get("AUTH_LOCAL", "").strip() == "1"
                              or os.path.exists(self.users_file))
        self.enabled = self.google_enabled or self.local_enabled
        self.allowed_domains = _split_lower(env.get("AUTH_ALLOWED_DOMAINS", ""))
        self.allowed_emails = _split_lower(env.get("AUTH_ALLOWED_EMAILS", ""))
        # URL pubblico del portale, es. https://timesheet.mantovanelli.org:50443
        self.public_base_url = env.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        self.session_secret = env.get("SESSION_SECRET", "").strip()
        self.session_max_age = int(env.get("SESSION_MAX_AGE_HOURS", "12")) * 3600
        if self.enabled and not self.session_secret:
            # Funziona, ma le sessioni si perdono a ogni riavvio del servizio
            self.session_secret = secrets.token_urlsafe(48)
        self.https_only = self.public_base_url.startswith("https://")

    def is_allowed(self, userinfo):
        """Verifica che l'account Google sia autorizzato ad accedere."""
        email = str(userinfo.get("email", "")).lower()
        if not email or not userinfo.get("email_verified"):
            return False
        if email in self.allowed_emails:
            return True
        # 'hd' è presente solo per gli account Google Workspace ed è firmato nel token
        hosted_domain = str(userinfo.get("hd", "")).lower()
        return bool(hosted_domain) and hosted_domain in self.allowed_domains


def _split_lower(value):
    return {v.strip().lower() for v in value.split(",") if v.strip()}


def current_user(request):
    return request.session.get("user") if "session" in request.scope else None


def build_router(settings):
    router = APIRouter()
    throttle = local_users.LoginThrottle()
    router.throttle = throttle  # esposto per i test
    oauth = None
    if settings.google_enabled:
        oauth = OAuth()
        oauth.register(
            name="google",
            client_id=settings.client_id,
            client_secret=settings.client_secret,
            server_metadata_url=GOOGLE_DISCOVERY_URL,
            client_kwargs={"scope": "openid email profile"},
        )
    router.oauth = oauth  # esposto per i test

    def redirect_uri(request):
        if settings.public_base_url:
            return settings.public_base_url + "/auth/callback"
        return str(request.url_for("auth_callback"))

    def start_session(request, user):
        request.session.clear()
        request.session["user"] = user

    @router.get("/login", include_in_schema=False)
    def login_page(request: Request, error: str = ""):
        if current_user(request):
            return RedirectResponse("/")
        return HTMLResponse(render_login_page(settings, error))

    if settings.local_enabled:
        @router.post("/login", include_in_schema=False)
        async def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
            key = username.strip().lower()
            if throttle.is_locked(key):
                return HTMLResponse(render_login_page(settings, "locked", username), status_code=429)
            user = await asyncio.to_thread(local_users.authenticate, username, password, settings.users_file)
            if not user:
                throttle.record_failure(key)
                await asyncio.sleep(0.4)  # rallenta i tentativi automatici
                return HTMLResponse(render_login_page(settings, "credentials", username), status_code=401)
            throttle.reset(key)
            start_session(request, {"email": user["username"], "name": user["name"],
                                    "picture": "", "method": "local"})
            return RedirectResponse("/", status_code=303)

    if settings.google_enabled:
        @router.get("/auth/login", include_in_schema=False)
        async def auth_login(request: Request):
            extra = {"prompt": "select_account"}
            if len(settings.allowed_domains) == 1 and not settings.allowed_emails:
                # Suggerisce a Google di mostrare solo gli account del dominio aziendale
                extra["hd"] = next(iter(settings.allowed_domains))
            return await oauth.google.authorize_redirect(request, redirect_uri(request), **extra)

        @router.get("/auth/callback", name="auth_callback", include_in_schema=False)
        async def auth_callback(request: Request):
            try:
                token = await oauth.google.authorize_access_token(request)
            except OAuthError:
                return RedirectResponse("/login?error=login")
            userinfo = token.get("userinfo") or {}
            if not settings.is_allowed(userinfo):
                request.session.clear()
                return RedirectResponse("/login?error=denied")
            start_session(request, {
                "email": userinfo.get("email"),
                "name": userinfo.get("name") or userinfo.get("email"),
                "picture": userinfo.get("picture", ""),
                "method": "google",
            })
            return RedirectResponse("/")

    @router.get("/logout", include_in_schema=False)
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login")

    return router


class AuthMiddleware:
    """Blocca ogni richiesta senza sessione valida (API -> 401, pagine -> /login)."""

    def __init__(self, app, settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.settings.enabled:
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        session = scope.get("session", {})
        user = session.get("user")
        if user and user.get("method") == "local" and not self._local_user_active(user):
            # Utente eliminato o disattivato dopo il login: la sessione decade subito
            session.clear()
            user = None
        if user or path in PUBLIC_PATHS or path == "/api/me":
            return await self.app(scope, receive, send)
        if path.startswith("/api/"):
            response = JSONResponse({"detail": "Autenticazione richiesta"}, status_code=401)
        else:
            response = RedirectResponse("/login")
        return await response(scope, receive, send)


    def _local_user_active(self, user):
        u = local_users.load_users(self.settings.users_file).get(str(user.get("email", "")).lower())
        return bool(u) and not u.get("disabled")


ERROR_MESSAGES = {
    "denied": "Questo account non è autorizzato ad accedere al portale. Usa l'account aziendale.",
    "login": "Accesso non riuscito o annullato. Riprova.",
    "credentials": "Nome utente o password non corretti.",
    "locked": "Troppi tentativi errati: riprova tra 15 minuti.",
}


def render_login_page(settings, error="", username=""):
    msg = ERROR_MESSAGES.get(error, "")
    error_html = f'<div class="err">{html.escape(msg)}</div>' if msg else ""
    local_form = ""
    if settings.local_enabled:
        local_form = f"""
    <form method="post" action="/login" autocomplete="on">
      <input name="username" placeholder="Nome utente" autocomplete="username" required
             autocapitalize="none" spellcheck="false" value="{html.escape(username)}" {'' if username else 'autofocus'}>
      <input name="password" type="password" placeholder="Password" autocomplete="current-password" required
             {'autofocus' if username else ''}>
      <button type="submit">Accedi</button>
    </form>"""
    google_button = ""
    if settings.google_enabled:
        divider = '<div class="sep"><span>oppure</span></div>' if settings.local_enabled else ""
        google_button = divider + GOOGLE_BUTTON
    subtitle = ("Accedi con il tuo account Google aziendale per controllare i timesheet."
                if settings.google_enabled and not settings.local_enabled
                else "Accedi per controllare i timesheet.")
    return f"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Accesso | Timesheet-AI</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0;
       font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI Variable", "Segoe UI", Inter, Roboto, sans-serif; }}
  body {{
    min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 16px;
    color: #f5f5f7;
    background:
      radial-gradient(1100px 620px at 8% -12%, rgba(200, 36, 63, 0.22), transparent 62%),
      radial-gradient(900px 560px at 102% 2%, rgba(94, 92, 230, 0.16), transparent 60%),
      radial-gradient(1000px 700px at 50% 118%, rgba(10, 132, 255, 0.12), transparent 62%),
      #0b0b10;
  }}
  .card {{
    width: 100%; max-width: 400px; padding: 40px 32px 32px; border-radius: 28px; text-align: center;
    background: linear-gradient(180deg, rgba(255,255,255,0.06) 0%, rgba(255,255,255,0) 45%), #1a1a23;
    border: 1px solid rgba(255,255,255,0.08);
    box-shadow: 0 1px 0 rgba(255,255,255,0.12) inset, 0 40px 100px rgba(0,0,0,0.6);
  }}
  img {{ height: 46px; margin-bottom: 18px; }}
  h1 {{ font-size: 1.5rem; font-weight: 700; letter-spacing: -0.02em; }}
  p {{ color: #9a9aa8; font-size: 0.92rem; margin: 8px 0 28px; line-height: 1.45; }}
  a.google {{
    display: flex; align-items: center; justify-content: center; gap: 12px; width: 100%;
    padding: 12px 18px; border-radius: 999px; text-decoration: none; font-weight: 600; font-size: 0.95rem;
    color: #1f1f1f; background: #ffffff; border: 1px solid rgba(255,255,255,0.2);
    box-shadow: 0 1px 0 rgba(255,255,255,0.6) inset, 0 8px 22px rgba(0,0,0,0.35);
    transition: transform .3s cubic-bezier(0.32,0.72,0,1);
  }}
  a.google:hover {{ transform: translateY(-1px); }}
  a.google svg {{ width: 18px; height: 18px; }}
  .err {{
    margin-bottom: 18px; padding: 10px 14px; border-radius: 14px; font-size: 0.85rem; text-align: left;
    background: linear-gradient(90deg, rgba(255,69,58,0.2), rgba(255,69,58,0.06)); color: #ffb4ae;
    box-shadow: inset 3px 0 0 #ff453a;
  }}
  form {{ display: flex; flex-direction: column; gap: 10px; }}
  input {{
    width: 100%; padding: 12px 16px; border-radius: 14px; font-size: 0.95rem; color: #f5f5f7;
    background: #101016; border: 1px solid rgba(255,255,255,0.12); outline: none;
    box-shadow: 0 1px 2px rgba(0,0,0,0.5) inset;
  }}
  input:focus {{ border-color: rgba(200,36,63,0.7); box-shadow: 0 0 0 4px rgba(200,36,63,0.15); }}
  button {{
    margin-top: 6px; padding: 12px 18px; border-radius: 999px; border: 1px solid rgba(255,255,255,0.14);
    font-weight: 600; font-size: 0.95rem; color: #fff; cursor: pointer;
    background: linear-gradient(180deg, #d72d4a 0%, #b01e37 100%);
    box-shadow: 0 1px 0 rgba(255,255,255,0.28) inset, 0 8px 22px rgba(200,36,63,0.35);
  }}
  .sep {{ display: flex; align-items: center; gap: 12px; margin: 20px 0; color: #6e6e7a; font-size: 0.8rem; }}
  .sep::before, .sep::after {{ content: ""; flex: 1; height: 1px; background: rgba(255,255,255,0.08); }}
  small {{ display: block; margin-top: 22px; color: #6e6e7a; font-size: 0.75rem; }}
</style>
</head>
<body>
  <main class="card">
    <img src="/logo.png" alt="Smeup">
    <h1>Timesheet-AI</h1>
    <p>{subtitle}</p>
    {error_html}
    {local_form}
    {google_button}
    <small>L'accesso è riservato agli account autorizzati.</small>
  </main>
</body>
</html>"""


GOOGLE_BUTTON = """
    <a class="google" href="/auth/login">
      <svg viewBox="0 0 48 48" aria-hidden="true"><path fill="#FFC107" d="M43.6 20.1H42V20H24v8h11.3C33.7 32.7 29.2 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.6-.4-3.9z"/><path fill="#FF3D00" d="m6.3 14.7 6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/><path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-8l-6.5 5C9.5 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.1H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.6-.4-3.9z"/></svg>
      Accedi con Google
    </a>
"""
