"""Behaviour regression tests (Phase 2b).

Runs offline: ChromaDB, Claude and the response cache are replaced with fakes.
Run from backend/:   venv/bin/python -m pytest tests -q
"""
import asyncio
import importlib.util
import os
import sys
import types

import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_DIR)

# test_security.py replaces app.services.chat_service in sys.modules with a stub,
# so load the real file under a private name to test it regardless of test order.
_spec = importlib.util.spec_from_file_location(
    "real_chat_service", os.path.join(BACKEND_DIR, "app", "services", "chat_service.py")
)
real_chat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real_chat)

FOOTNOTE = "\n\n---\n📚 **Sources:**\n- BAWS Vol 1"


class FakeCache:
    def __init__(self):
        self.store = {}

    def get(self, question, language):
        return self.store.get((question, language))

    def set(self, question, language, result):
        self.store[(question, language)] = result


class FakeMessages:
    """Stands in for client.beta.messages; `script` lists what each call returns or raises."""

    def __init__(self):
        self.calls = []
        self.script = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        n = len(self.calls)
        outcome = self.script.pop(0) if self.script else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "refusal":
            return types.SimpleNamespace(stop_reason="refusal", content=[], _request_id="req_x",
                                         stop_details=types.SimpleNamespace(category="general_harms"))
        return types.SimpleNamespace(
            stop_reason="end_turn", _request_id="req_x", stop_details=None,
            content=[types.SimpleNamespace(type="thinking", thinking=""),  # thinking can come first
                     types.SimpleNamespace(type="text", text=f"answer {n}")],
        )


@pytest.fixture
def svc(monkeypatch):
    service = real_chat.ChatService.__new__(real_chat.ChatService)  # skip ChromaDB/Claude setup
    service.search_queries = []

    def fake_search(query, n_results=3):
        service.search_queries.append(query)
        return "some context", ["BAWS Vol 1"]

    service.search_all_sources = fake_search
    service.claude_client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=FakeMessages()))
    cache = FakeCache()
    monkeypatch.setattr(real_chat, "response_cache", cache)
    service.cache = cache
    return service


def ask(service, question, history=None, session_id="s1"):
    return asyncio.run(service.get_response(question, session_id=session_id, chat_history=history))


# ---------- #5: conversation memory ----------

def test_history_is_sent_to_claude_without_footnote(svc):
    history = [
        {"role": "user", "content": "What is annihilation of caste?"},
        {"role": "assistant", "content": "It is my speech." + FOOTNOTE},
    ]
    ask(svc, "Tell me more about it")
    ask(svc, "Tell me more about it", history=history)
    messages = svc.claude_client.beta.messages.calls[-1]["messages"]
    assert messages[:2] == [
        {"role": "user", "content": "What is annihilation of caste?"},
        {"role": "assistant", "content": "It is my speech."},
    ]
    assert messages[2]["role"] == "user" and "Tell me more about it" in messages[2]["content"]


def test_follow_up_skips_cache_and_searches_with_previous_question(svc):
    ask(svc, "Tell me more")  # standalone: cached
    assert ("Tell me more", "en") in svc.cache.store
    history = [{"role": "user", "content": "Who was Phule?"}, {"role": "assistant", "content": "A reformer."}]
    result = ask(svc, "Tell me more", history=history)
    assert len(svc.claude_client.beta.messages.calls) == 2  # cache was not used for the follow-up
    assert result["response"].startswith("answer 2")
    assert svc.search_queries[-1] == "Who was Phule?\nTell me more"
    assert svc.cache.store[("Tell me more", "en")]["response"].startswith("answer 1")  # follow-up not cached


def test_cached_answer_returns_callers_session_id(svc):
    ask(svc, "What is democracy?", session_id="first")
    result = ask(svc, "What is democracy?", session_id="second")
    assert len(svc.claude_client.beta.messages.calls) == 1
    assert result["session_id"] == "second"


def test_clean_history_enforces_shape_and_limits(svc):
    raw = (
        [{"role": "assistant", "content": "orphan"}, "junk", {"role": "system", "content": "x"},
         {"role": "user", "content": 5}, {"role": "user", "content": "   "}]
        + [{"role": r, "content": f"{r} {i}"} for i in range(8) for r in ("user", "assistant")]
        + [{"role": "user", "content": "x" * 5000}]  # trailing user turn: dropped
    )
    cleaned = svc._clean_history(raw)
    assert len(cleaned) == svc.MAX_HISTORY_MESSAGES
    assert cleaned[0]["role"] == "user" and cleaned[-1]["role"] == "assistant"
    assert all(a["role"] != b["role"] for a, b in zip(cleaned, cleaned[1:]))
    assert cleaned[-1]["content"] == "assistant 7"
    long = svc._clean_history([{"role": "user", "content": "y" * 5000}, {"role": "assistant", "content": "ok"}])
    assert len(long[0]["content"]) == svc.MAX_HISTORY_CHARS


def test_clean_history_handles_missing_history(svc):
    assert svc._clean_history(None) == []
    assert svc._clean_history([{"role": "user", "content": "only a question"}]) == []


# ---------- Claude model migration (claude-sonnet-4-5 retired 2026-11-30) ----------

def test_request_uses_current_model_without_temperature(svc):
    ask(svc, "What is democracy?")
    call = svc.claude_client.beta.messages.calls[-1]
    assert call["model"] == "claude-sonnet-5-5"
    assert "temperature" not in call  # rejected by Claude Sonnet 5.5
    assert call["output_config"] == {"effort": "low"}
    assert call["extra_body"] == {"fallbacks": "default"}
    assert call["betas"] == ["server-side-fallback-2026-07-01"]


def test_answer_read_from_text_block_after_thinking_block(svc):
    assert ask(svc, "What is democracy?")["response"].startswith("answer 1\n\n---")


@pytest.mark.parametrize("outcome", ["refusal", RuntimeError("404 model not found")])
def test_failed_answer_is_reported_and_not_cached(svc, outcome):
    svc.claude_client.beta.messages.script = [outcome]
    result = ask(svc, "What is democracy?")
    assert result["response"] == svc.UNAVAILABLE_MESSAGE and result["sources"] == []
    assert ("What is democracy?", "en") not in svc.cache.store
    assert ask(svc, "What is democracy?")["response"].startswith("answer 2")  # next try reaches Claude


# ---------- #8: health check and unknown API paths ----------

@pytest.fixture
def client(monkeypatch, tmp_path):
    """main.py with a stub chat service and a temporary webapp/index.html."""
    from conftest import AsgiClient

    stub = types.ModuleType("app.services.chat_service")
    stub.ChatService = type("StubChat", (), {"get_sample_questions": lambda self, language="en": []})
    monkeypatch.setitem(sys.modules, "app.services.chat_service", stub)
    from app.services import otp_service
    monkeypatch.setattr(otp_service.OTPService, "_init_tables", lambda self: None)  # no DynamoDB
    for name in ("app.main", "app.api.routes"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    index = tmp_path / "index.html"
    index.write_text("<html>page</html>")
    real_exists = os.path.exists
    monkeypatch.setattr(os.path, "exists",
                        lambda p: True if p == "/home/ubuntu/ambedkar-ai/webapp/index.html" else real_exists(p))
    import fastapi.responses
    real_file_response = fastapi.responses.FileResponse
    monkeypatch.setattr(fastapi.responses, "FileResponse", lambda path, *a, **k: real_file_response(str(index)))

    import app.main
    return AsgiClient(app.main.app)


def test_root_health_returns_json(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "healthy"}


def test_unknown_api_path_is_404_json(client):
    r = client.get("/api/v1/does-not-exist")
    assert r.status_code == 404 and r.json() == {"detail": "Not found"}


def test_auth_routes_only_under_auth_prefix(client):
    assert client.post("/api/v1/login", json={}).status_code in (404, 405)
    assert client.post("/api/v1/auth/login", json={}).status_code == 422  # exists, body invalid


def test_web_page_still_served(client):
    assert client.get("/").text == "<html>page</html>"
    assert client.get("/some/page").text == "<html>page</html>"
