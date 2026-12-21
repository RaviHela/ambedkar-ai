"""Security regression tests (Phase 2a).

Runs offline: AWS, email, geolocation and the RAG chat service are stubbed.
Run from backend/:   venv/bin/python -m pytest tests -q
"""
import io
import os
import sys
import types
import contextlib
from datetime import datetime, timedelta

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_DIR)

# Must be set before app.config is imported (load_dotenv never overrides existing env vars).
TEST_SECRET = "t" * 64
os.environ["JWT_SECRET_KEY"] = TEST_SECRET
os.environ["ADMIN_EMAILS"] = "Admin@Example.com, ops@example.com"

# Stub the heavy RAG chat service (embedding model, ChromaDB, Claude) before routes import it.
_fake_chat = types.ModuleType("app.services.chat_service")


class _FakeChatService:
    def get_sample_questions(self, language="en"):
        return []


_fake_chat.ChatService = _FakeChatService
sys.modules["app.services.chat_service"] = _fake_chat

from app.services import otp_service as otp_module  # noqa: E402

# No DynamoDB table creation and no real email.
otp_module.OTPService._init_tables = lambda self: None
SENT_CODES = {}


def _fake_send(self, to_email, otp):
    SENT_CODES[to_email] = otp
    return True


otp_module.EmailService.send_otp = _fake_send

import asyncio  # noqa: E402
import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from app.api import auth_routes, routes  # noqa: E402
from app.services.jwt_service import JWTService  # noqa: E402
from app.config import Config  # noqa: E402

auth_routes.otp_service.get_user_by_identifier = lambda identifier: None


async def _no_location(ip):
    return None


auth_routes.geo_service.get_location_from_ip = _no_location

# Same wiring as app/main.py (which can't be imported here: it loads the web app and static files).
app = FastAPI()
app.include_router(auth_routes.router, prefix="/api/v1/auth")
app.include_router(routes.router, prefix="/api/v1")


class _SyncClient:
    """Minimal sync wrapper over httpx's ASGI transport.

    Starlette's TestClient in the pinned fastapi 0.104 is incompatible with the pinned httpx 0.28.
    """

    def _call(self, method, url, **kw):
        async def go():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                return await c.request(method, url, **kw)
        return asyncio.run(go())

    def get(self, url, **kw):
        return self._call("GET", url, **kw)

    def post(self, url, **kw):
        return self._call("POST", url, **kw)


client = _SyncClient()
otp = auth_routes.otp_service

SIGNUP = {
    "first_name": "Test",
    "last_name": "User",
    "phone_number": "+919999999999",
    "pincode": "560001",
    "date_of_birth": "1990-01-01",
}


def _signup(email):
    return client.post("/api/v1/auth/send-otp", json={**SIGNUP, "email": email})


def _verify(email, code):
    return client.post("/api/v1/auth/verify-otp-only", json={"email": email, "otp": code})


def _wrong(code):
    return f"{(int(code) + 1 - 100000) % 900000 + 100000}"


def _skip_cooldown(email):
    otp.otp_store[email]["last_sent"] = datetime.now() - timedelta(seconds=otp.resend_cooldown_seconds + 1)


# ---------- #1 OTP brute force ----------

def test_signup_request_succeeds():
    r = _signup("ok@example.com")
    assert r.status_code == 200, r.text
    assert len(SENT_CODES["ok@example.com"]) == 6


def test_correct_code_verifies():
    email = "good@example.com"
    _signup(email)
    r = _verify(email, SENT_CODES[email])
    assert r.status_code == 200, r.text
    assert otp.is_otp_verified(email)


def test_code_locks_after_max_attempts_even_if_correct_code_follows():
    email = "brute@example.com"
    _signup(email)
    code = SENT_CODES[email]
    for i in range(otp.MAX_OTP_ATTEMPTS - 1):
        r = _verify(email, _wrong(code))
        assert r.status_code == 400, (i, r.text)
    r = _verify(email, _wrong(code))
    assert r.status_code == 429 and "Too many" in r.json()["detail"]
    # The real code is now burned too.
    r = _verify(email, code)
    assert r.status_code == 429
    assert not otp.is_otp_verified(email)


def test_new_code_after_lock_works_once_cooldown_passes():
    email = "relock@example.com"
    _signup(email)
    for _ in range(otp.MAX_OTP_ATTEMPTS):
        _verify(email, "000000")
    r = client.post("/api/v1/auth/resend-otp", json={"email": email})
    assert r.status_code == 429  # still inside cooldown
    _skip_cooldown(email)
    r = client.post("/api/v1/auth/resend-otp", json={"email": email})
    assert r.status_code == 200, r.text
    assert _verify(email, SENT_CODES[email]).status_code == 200


def test_send_otp_has_cooldown_so_attempts_cannot_be_reset_freely():
    email = "spam@example.com"
    assert _signup(email).status_code == 200
    r = _signup(email)
    assert r.status_code == 429 and "wait" in r.json()["detail"]
    _skip_cooldown(email)
    assert _signup(email).status_code == 200


def test_expired_code_rejected():
    email = "late@example.com"
    _signup(email)
    otp.otp_store[email]["expires_at"] = datetime.now() - timedelta(seconds=1)
    r = _verify(email, SENT_CODES[email])
    assert r.status_code == 400 and "expired" in r.json()["detail"]


def test_unknown_email_rejected():
    assert _verify("nobody@example.com", "123456").status_code == 400


def test_otp_never_written_to_logs():
    email = "quiet@example.com"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _signup(email)
        _skip_cooldown(email)
        client.post("/api/v1/auth/resend-otp", json={"email": email})
    assert SENT_CODES[email] not in buf.getvalue()


def test_generated_codes_are_six_digits():
    codes = {otp.generate_otp() for _ in range(2000)}
    assert all(len(c) == 6 and c.isdigit() and 100000 <= int(c) <= 999999 for c in codes)
    assert len(codes) > 1900  # not trivially repeating


def test_password_check():
    stored = otp.hash_password("correct horse")
    assert otp.verify_password(stored, "correct horse")
    assert not otp.verify_password(stored, "wrong")
    assert not otp.verify_password("garbage", "x")


# ---------- #2 admin-only cache endpoints ----------

def _token(email):
    return JWTService().create_token("user_1", email)


@pytest.mark.parametrize("method,path", [("post", "/api/v1/cache/clear"), ("get", "/api/v1/cache/stats")])
def test_cache_endpoints_admin_only(method, path):
    call = getattr(client, method)
    assert call(path).status_code in (401, 403)  # no token
    r = call(path, headers={"Authorization": f"Bearer {_token('someone@example.com')}"})
    assert r.status_code == 403
    r = call(path, headers={"Authorization": f"Bearer {_token('admin@example.com')}"})  # case-insensitive
    assert r.status_code == 200, r.text


def test_admin_list_parsing():
    assert Config.ADMIN_EMAILS == {"admin@example.com", "ops@example.com"}


# ---------- #4 JWT secret ----------

@pytest.mark.parametrize("secret", ["", "short-secret"])
def test_jwt_refuses_missing_or_weak_secret(monkeypatch, secret):
    monkeypatch.setattr(Config, "JWT_SECRET_KEY", secret)
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        JWTService()


def test_jwt_round_trip_and_tamper():
    svc = JWTService()
    tok = svc.create_token("user_42", "a@b.c")
    assert svc.verify_token(tok)["sub"] == "user_42"
    assert svc.verify_token(tok[:-2] + ("aa" if tok[-2:] != "aa" else "bb")) is None
