"""Shared test setup.

Runs before any test module is imported, so settings read by app.config at
import time are in place no matter which test file pytest collects first.
"""
import asyncio
import os

import httpx

# Keep tests away from real AWS: dummy credentials in the environment take
# precedence over any real profile or `aws login` session on this machine.
for _key, _value in {
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_SESSION_TOKEN": "testing",
    "AWS_DEFAULT_REGION": "ap-south-1",
}.items():
    os.environ[_key] = _value
os.environ.pop("AWS_PROFILE", None)

# App settings (load_dotenv never overrides existing env vars).
os.environ["JWT_SECRET_KEY"] = "t" * 64
os.environ["ADMIN_EMAILS"] = "Admin@Example.com, ops@example.com"


class AsgiClient:
    """Minimal sync client over httpx's ASGI transport.

    Starlette's TestClient in the pinned fastapi 0.104 is incompatible with the pinned httpx 0.28.
    """

    def __init__(self, app):
        self.app = app

    def _call(self, method, url, **kw):
        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                return await c.request(method, url, **kw)
        return asyncio.run(go())

    def get(self, url, **kw):
        return self._call("GET", url, **kw)

    def post(self, url, **kw):
        return self._call("POST", url, **kw)
