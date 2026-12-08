"""Agent endpoint tests."""
import pytest
import httpx
from unittest.mock import AsyncMock, MagicMock, patch


def _make_types_mock():
    types = MagicMock()
    types.Part = MagicMock(side_effect=lambda **kw: MagicMock(**kw))
    types.Content = MagicMock(side_effect=lambda **kw: MagicMock(**kw))
    types.GenerateContentConfig = MagicMock(side_effect=lambda **kw: MagicMock(**kw))
    types.Blob = MagicMock(side_effect=lambda **kw: MagicMock(**kw))
    return types


def _make_gemini_client_mock(text: str = "Test agent response."):
    usage = MagicMock()
    usage.total_token_count = 15

    response = MagicMock()
    response.text = text
    response.usage_metadata = usage
    response.candidates = []

    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=response)
    return client


def _make_error_gemini_client(exc: Exception):
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(side_effect=exc)
    return client


def _openai_compat_429():
    """Returns an AsyncMock that raises HTTP 429 — makes Groq/Cerebras skip."""
    resp = httpx.Response(429, request=httpx.Request("POST", "http://x.test"))
    exc  = httpx.HTTPStatusError("429 Too Many Requests", request=resp.request, response=resp)
    return AsyncMock(side_effect=exc)


def _make_client_error(code: int, status: str = ""):
    from google.genai import errors as genai_errors
    err = genai_errors.ClientError.__new__(genai_errors.ClientError)
    err.code    = code
    err.status  = status
    err.message = f"HTTP {code}"
    err.args    = (f"{code} {status}",)
    return err


def _make_server_error(code: int = 503):
    from google.genai import errors as genai_errors
    err = genai_errors.ServerError.__new__(genai_errors.ServerError)
    err.code    = code
    err.status  = "UNAVAILABLE"
    err.message = f"HTTP {code}"
    err.args    = (f"{code} UNAVAILABLE",)
    return err


# ── helpers that patch the full provider stack ─────────────────────────────────

def _compat_skip():
    """Patch _call_openai_compat → 429 so Groq/Cerebras are skipped."""
    return patch("app.services.agent_service._call_openai_compat", _openai_compat_429())


def _gemini_ok(text: str = "Test agent response."):
    return patch(
        "app.services.agent_service._get_gemini_client",
        return_value=_make_gemini_client_mock(text),
    )


def _gemini_err(exc: Exception):
    return patch(
        "app.services.agent_service._get_gemini_client",
        return_value=_make_error_gemini_client(exc),
    )


# -- Happy-path tests ----------------------------------------------------------

@pytest.mark.asyncio
async def test_chat_accepts_role_field(client, auth_headers, board):
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_ok("Here is your developer-focused review."):
        r = await client.post(
            "/api/agent/chat",
            json={
                "board_id": board["id"],
                "message":  "Review this board.",
                "history":  [],
                "role":     "developer",
            },
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert "response" in data
    assert data["response"] == "Here is your developer-focused review."
    assert "token_count" in data
    assert "message_id" in data


@pytest.mark.asyncio
async def test_chat_without_role_still_works(client, auth_headers, board):
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_ok("Generic board review."):
        r = await client.post(
            "/api/agent/chat",
            json={
                "board_id": board["id"],
                "message":  "What is on this board?",
                "history":  [],
            },
            headers=auth_headers,
        )

    assert r.status_code == 200
    assert r.json()["response"] == "Generic board review."


# -- Error classification tests -----------------------------------------------

@pytest.mark.asyncio
async def test_chat_quota_exhausted_returns_error_card(client, auth_headers, board):
    """When ALL providers are rate-limited the user sees all_providers_exhausted."""
    exc = _make_client_error(429, "RESOURCE_EXHAUSTED")
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert data["error"]["code"] == "all_providers_exhausted"
    assert data["error"]["retry_advice"] == "wait_24h"
    assert "24 hours" in data["error"]["user_message"]
    assert "request_id" in data["error"]
    assert data.get("response") is None


@pytest.mark.asyncio
async def test_chat_rate_limited_returns_error_card(client, auth_headers, board):
    """429 from all providers → all_providers_exhausted, not rate_limited."""
    exc = _make_client_error(429, "RATE_LIMIT_EXCEEDED")
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert data["error"]["code"] == "all_providers_exhausted"
    assert data["error"]["retry_advice"] == "wait_24h"


@pytest.mark.asyncio
async def test_chat_service_unavailable_returns_error_card(client, auth_headers, board):
    exc = _make_server_error(503)
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert data["error"]["code"] == "service_unavailable"
    assert data["error"]["retry_advice"] == "retry_now"


@pytest.mark.asyncio
async def test_chat_invalid_request_returns_error_card(client, auth_headers, board):
    exc = _make_client_error(400, "BAD_REQUEST")
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert data["error"]["code"] == "invalid_request"
    assert data["error"]["retry_advice"] == "edit_request"


@pytest.mark.asyncio
async def test_chat_auth_failure_returns_error_card(client, auth_headers, board):
    exc = _make_client_error(401, "UNAUTHENTICATED")
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert data["error"]["code"] == "auth_failure"
    assert data["error"]["retry_advice"] == "contact_admin"


@pytest.mark.asyncio
async def test_chat_unknown_exception_falls_to_unknown_code(client, auth_headers, board):
    exc = RuntimeError("Unexpected failure without status code")
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    assert r.status_code == 200
    data = r.json()
    assert data["error"]["code"] == "unknown"
    assert data["error"]["retry_advice"] == "retry_now"


# -- request_id shape test -----------------------------------------------------

@pytest.mark.asyncio
async def test_error_response_has_uuid_request_id(client, auth_headers, board):
    exc = _make_server_error(500)
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        r = await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello", "history": []},
            headers=auth_headers,
        )

    data = r.json()
    assert "request_id" in data["error"]
    assert len(data["error"]["request_id"]) == 36  # UUID format


# -- User message persistence on error (FR-7) ----------------------------------

@pytest.mark.asyncio
async def test_user_message_persisted_on_error(client, auth_headers, board):
    """User message must be in DB even when the LLM call fails."""
    from sqlalchemy import select
    from app.models import ChatMessage
    from app.database import AsyncSessionLocal

    exc = _make_server_error(503)
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_err(exc):
        await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "persist me on error", "history": []},
            headers=auth_headers,
        )

    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(ChatMessage).where(
                ChatMessage.board_id == board["id"],
                ChatMessage.role == "user",
            )
        )
        msgs = result.scalars().all()

    assert any(m.content == "persist me on error" for m in msgs), \
        "User message should be persisted even when the LLM fails"


# -- Health endpoint -----------------------------------------------------------

@pytest.mark.asyncio
async def test_health_agent_ok_initially(client):
    import app.services.agent_service as svc
    svc._consecutive_failures = 0
    svc._last_error_code = None

    r = await client.get("/health/agent")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["last_error"] is None
    assert "checked_at" in data


@pytest.mark.asyncio
async def test_health_agent_degraded_after_some_failures(client):
    import app.services.agent_service as svc
    svc._consecutive_failures = 3
    svc._last_error_code = "service_unavailable"

    r = await client.get("/health/agent")
    data = r.json()
    assert data["status"] == "degraded"
    assert data["last_error"] == "service_unavailable"

    svc._consecutive_failures = 0
    svc._last_error_code = None


@pytest.mark.asyncio
async def test_health_agent_down_after_five_failures(client):
    import app.services.agent_service as svc
    svc._consecutive_failures = 5
    svc._last_error_code = "quota_exhausted"

    r = await client.get("/health/agent")
    data = r.json()
    assert data["status"] == "down"

    svc._consecutive_failures = 0
    svc._last_error_code = None


# ── History endpoint: persistence, author_name, pagination (PRD-14) ──────────

@pytest.mark.asyncio
async def test_history_returns_persisted_messages(client, auth_headers, board):
    """Messages sent via /chat must appear in /history with correct fields."""
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_ok("Agent reply."):
        await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "hello history", "history": []},
            headers=auth_headers,
        )

    r = await client.get(f"/api/agent/boards/{board['id']}/history", headers=auth_headers)
    assert r.status_code == 200
    msgs = r.json()
    assert len(msgs) == 2
    roles = {m["role"] for m in msgs}
    assert roles == {"user", "assistant"}
    user_msg  = next(m for m in msgs if m["role"] == "user")
    agent_msg = next(m for m in msgs if m["role"] == "assistant")
    assert user_msg["content"]  == "hello history"
    assert agent_msg["content"] == "Agent reply."
    assert "created_at" in user_msg
    assert "id" in user_msg


@pytest.mark.asyncio
async def test_history_includes_author_name_for_user_messages(client, auth_headers, board):
    """User messages must carry the sender's full_name in author_name."""
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_ok("ok"):
        await client.post(
            "/api/agent/chat",
            json={"board_id": board["id"], "message": "who am i", "history": []},
            headers=auth_headers,
        )

    r = await client.get(f"/api/agent/boards/{board['id']}/history", headers=auth_headers)
    msgs      = r.json()
    user_msg  = next(m for m in msgs if m["role"] == "user")
    agent_msg = next(m for m in msgs if m["role"] == "assistant")
    assert user_msg["author_name"] is not None
    assert len(user_msg["author_name"]) > 0
    assert agent_msg["author_name"] is None


@pytest.mark.asyncio
async def test_history_offset_pagination(client, auth_headers, board):
    """offset parameter shifts the window — offset=2 skips the 2 oldest messages."""
    with patch("app.services.agent_service.types", _make_types_mock()), \
         _compat_skip(), \
         _gemini_ok("reply"):
        for i in range(3):
            await client.post(
                "/api/agent/chat",
                json={"board_id": board["id"], "message": f"msg{i}", "history": []},
                headers=auth_headers,
            )

    full        = await client.get(
        f"/api/agent/boards/{board['id']}/history?limit=6", headers=auth_headers
    )
    with_offset = await client.get(
        f"/api/agent/boards/{board['id']}/history?limit=6&offset=2", headers=auth_headers
    )
    assert full.status_code == 200
    assert with_offset.status_code == 200
    assert len(full.json()) == 6          # 3 user + 3 assistant
    assert len(with_offset.json()) == 4   # 6 total − 2 skipped


@pytest.mark.asyncio
async def test_history_invalid_offset_rejected(client, auth_headers, board):
    """offset < 0 must return 400."""
    r = await client.get(
        f"/api/agent/boards/{board['id']}/history?offset=-1", headers=auth_headers
    )
    assert r.status_code == 400


# -- Free-tier routing (size-aware provider chain) ----------------------------

def _http_err(code: int):
    resp = httpx.Response(code, request=httpx.Request("POST", "http://x.test"))
    return httpx.HTTPStatusError(f"{code}", request=resp.request, response=resp)


def _big_board():
    """Simulate a large board: a 40K-char system prompt (beyond Groq's budget)."""
    return patch("app.services.agent_service.build_system_prompt",
                 lambda ctx, role=None: "BOARD " * 8_000)


def _groq_key():
    return patch("app.services.agent_service.settings.groq_api_key", "test-groq-key")


async def _post(client, auth_headers, board, message="Review this board."):
    return await client.post(
        "/api/agent/chat",
        json={"board_id": board["id"], "message": message, "history": []},
        headers=auth_headers,
    )


@pytest.mark.asyncio
async def test_small_prompt_uses_fast_groq_first(client, auth_headers, board):
    compat = AsyncMock(return_value=("Fast answer.", 10))
    gemini = _make_gemini_client_mock("Gemini answer.")
    with patch("app.services.agent_service.types", _make_types_mock()), _groq_key(), \
         patch("app.services.agent_service._call_openai_compat", compat), \
         patch("app.services.agent_service._get_gemini_client", return_value=gemini):
        r = await _post(client, auth_headers, board, "hi")
    assert r.json()["response"] == "Fast answer."
    assert compat.await_args.args[0]["model"] == "openai/gpt-oss-120b"
    gemini.aio.models.generate_content.assert_not_awaited()


@pytest.mark.asyncio
async def test_large_prompt_skips_groq_and_uses_gemini(client, auth_headers, board):
    """A prompt bigger than Groq's free per-minute budget must not be sent to
    Groq at all (it would fail with HTTP 413); Gemini answers instead."""
    compat = AsyncMock(return_value=("should not be used", 10))
    gemini = _make_gemini_client_mock("Gemini handled the big board.")
    with patch("app.services.agent_service.types", _make_types_mock()), _groq_key(), \
         patch("app.services.agent_service._call_openai_compat", compat), \
         patch("app.services.agent_service._get_gemini_client", return_value=gemini), \
         _big_board():
        r = await _post(client, auth_headers, board)
    assert r.json()["response"] == "Gemini handled the big board."
    compat.assert_not_awaited()
    assert gemini.aio.models.generate_content.await_args.kwargs["model"] == "gemini-3.8-flash"


@pytest.mark.asyncio
async def test_groq_413_fails_over_instead_of_erroring(client, auth_headers, board):
    compat = AsyncMock(side_effect=_http_err(413))
    with patch("app.services.agent_service.types", _make_types_mock()), _groq_key(), \
         patch("app.services.agent_service._call_openai_compat", compat), \
         _gemini_ok("Recovered via Gemini."):
        r = await _post(client, auth_headers, board, "hi")
    assert r.json()["response"] == "Recovered via Gemini."


@pytest.mark.asyncio
async def test_retired_gemini_model_falls_back_to_second_gemini(client, auth_headers, board):
    gemini = _make_gemini_client_mock("Lite model answer.")
    gemini.aio.models.generate_content = AsyncMock(
        side_effect=[_make_client_error(404, "NOT_FOUND"), MagicMock(
            text="Lite model answer.", usage_metadata=MagicMock(total_token_count=5),
            candidates=[],
        )]
    )
    with patch("app.services.agent_service.types", _make_types_mock()), _compat_skip(), \
         patch("app.services.agent_service._get_gemini_client", return_value=gemini), \
         _big_board():
        r = await _post(client, auth_headers, board)
    assert r.json()["response"] == "Lite model answer."
    models = [c.kwargs["model"] for c in gemini.aio.models.generate_content.await_args_list]
    assert models == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]


@pytest.mark.asyncio
async def test_compact_pass_answers_when_gemini_quota_gone(client, auth_headers, board):
    """Big board + every Gemini quota exhausted → Groq is retried with the
    compact board summary rather than telling the user to wait 24 hours."""
    compat = AsyncMock(return_value=("Compact answer.", 10))
    with patch("app.services.agent_service.types", _make_types_mock()), _groq_key(), \
         patch("app.services.agent_service._call_openai_compat", compat), \
         _gemini_err(_make_client_error(429, "RESOURCE_EXHAUSTED")), _big_board():
        r = await _post(client, auth_headers, board)
    assert r.json()["response"] == "Compact answer."
    system_sent = compat.await_args_list[0].args[2]
    assert "BOARD BOARD" not in system_sent      # compact summary, not full board
    assert len(system_sent) < 14_000
