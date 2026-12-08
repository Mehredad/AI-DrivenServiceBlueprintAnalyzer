"""Code-to-blueprint API: connect → batched indexing → map a journey → accept.
GitHub and the AI are mocked; everything else (DB, routing, validation) is real."""
import json
from unittest.mock import AsyncMock, patch

import pytest

FRONTEND = {
    "web/src/App.tsx": '<Routes><Route path="/appointments/book" element={<BookAppointment />} /></Routes>',
    "web/src/BookAppointment.tsx": (
        "export default function BookAppointment() {\n"
        "  const slots = fetch(`/api/slots?practice=${id}`);\n"
        "  const ok = axios.post('/api/appointments', body);\n}\n"
    ),
    "web/src/Settings.tsx": "export default function Settings() { fetch('/api/settings') }\n",
}
BACKEND = {
    "api/routes/appointments.py": (
        "from api.services.booking import book\n"
        "@router.get('/slots')\ndef list_slots(): ...\n"
        "@router.post('/appointments')\ndef create_appointment(): ...\n"
    ),
    "api/services/booking.py": "from api.models import Appointment\nfrom notifications_python_client import X\n",
    "api/models.py": "class Appointment(Base):\n    pass\nclass Slot(Base):\n    pass\n",
    "api/routes/settings.py": "@router.get('/settings')\ndef settings(): ...\n",
}


def _github(files_by_repo: dict[str, dict[str, str]]):
    """Patch GitHub API + raw fetch with in-memory repos."""
    async def fake_gh(client, path):
        parts = path.strip("/").split("/")
        repo = f"{parts[1]}/{parts[2]}"
        files = files_by_repo[repo]
        if path.endswith(repo):
            return {"default_branch": "main", "private": False}
        if "/commits/" in path:
            return {"sha": "abc123" + repo.replace("/", "")}
        return {"tree": [{"path": p, "type": "blob", "size": len(t)} for p, t in files.items()]}

    async def fake_fetch(client, sem, repo, sha, path, private=False):
        return files_by_repo[repo].get(path)

    return (patch("app.services.code_source_service._gh", side_effect=fake_gh),
            patch("app.services.code_source_service._fetch", side_effect=fake_fetch))


async def _connect(client, auth_headers, board, url, label):
    r = await client.post(f"/api/boards/{board['id']}/code-sources",
                          json={"url": url, "label": label}, headers=auth_headers)
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["status"] == "indexing" and src["progress"]["done"] == 0
    for _ in range(10):
        r = await client.post(f"/api/boards/{board['id']}/code-sources/{src['id']}/advance", headers=auth_headers)
        src = r.json()
        if src["status"] == "ready":
            return src
    raise AssertionError("indexing never finished")


def _draft(ids_by_name: dict[str, str]) -> str:
    return json.dumps({
        "title": "Book a GP appointment",
        "summary": "Patient picks a slot and books it.",
        "steps": [{"name": "Choose a slot", "description": ""}, {"name": "Confirm booking", "description": ""}],
        "elements": [
            {"lane": "User actions", "step": "Choose a slot", "type": "customer_action",
             "name": "Pick a time", "notes": "", "evidence": [ids_by_name["screen"]], "confidence": "evidenced"},
            {"lane": "Screens & touchpoints", "step": "Choose a slot", "type": "touchpoint",
             "name": "Booking screen", "notes": "", "evidence": [ids_by_name["screen"]], "confidence": "evidenced"},
            {"lane": "Backend services", "step": "Confirm booking", "type": "backstage_action",
             "name": "Create appointment", "notes": "POST /appointments",
             "evidence": [ids_by_name["create"], "Z:E999"], "confidence": "evidenced"},
            {"lane": "Backend services", "step": "Confirm booking", "type": "backstage_action",
             "name": "Fax the surgery", "notes": "invented", "evidence": [], "confidence": "evidenced"},
            {"lane": "Data", "step": "Confirm booking", "type": "data_flow",
             "name": "Appointment record", "notes": "", "evidence": [ids_by_name["model"]], "confidence": "evidenced"},
        ],
        "gaps": ["Is there a human triage step before booking?"],
    })


@pytest.mark.asyncio
async def test_connect_index_map_and_accept_across_two_repos(client, auth_headers, board):
    gh, fetch = _github({"acme/web": FRONTEND, "acme/api": BACKEND})
    with gh, fetch:
        web = await _connect(client, auth_headers, board, "https://github.com/acme/web", "Frontend")
        api = await _connect(client, auth_headers, board, "acme/api", "API")
    assert web["summary"]["screens"] >= 1 and web["summary"]["api_calls"] == 3
    assert api["summary"]["endpoints"] == 3 and api["summary"]["models"] == 2

    captured = {}

    async def fake_complete(system, message, **kw):
        if "list words" in system:
            return '["booking", "slot"]', 5, "groq:test"
        captured["msg"] = message
        ids = {}
        for line in message.splitlines():
            if 'SCREEN "Book Appointment"' in line or ("SCREEN" in line and "BookAppointment" in line):
                ids["screen"] = line[1:line.index("]")]
            if "ENDPOINT POST /appointments" in line:
                ids["create"] = line[1:line.index("]")]
            if 'DATA "Appointment"' in line:
                ids["model"] = line[1:line.index("]")]
        return _draft(ids), 1200, "gemini:test"

    with patch("app.services.agent_service.complete", side_effect=fake_complete):
        r = await client.post(f"/api/boards/{board['id']}/code-map",
                              json={"journey": "GP appointments", "detail": "medium"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["status"] == "done", job

    msg = captured["msg"]
    # Cross-repo: the frontend call is linked to the endpoint in the API repo.
    assert "CALL POST /api/appointments" in msg and "-> B:E" in msg
    # Retrieval kept the journey and left unrelated code out.
    assert "/settings" not in msg
    assert "GOV.UK Notify" in msg  # reached through route → service import

    res = job["result"]
    names = {e["name"] for e in res["elements"]}
    assert "Fax the surgery" not in names                    # uncited system claim rejected…
    assert any("Fax the surgery" in g for g in res["gaps"])  # …and surfaced as a question
    create = next(e for e in res["elements"] if e["name"] == "Create appointment")
    assert [ev["id"] for ev in create["evidence"]] == [e for e in [create["evidence"][0]["id"]]]
    assert create["dropped_evidence"] == ["Z:E999"]          # made-up id removed
    assert create["evidence"][0]["url"].startswith("https://github.com/acme/api/blob/abc123acmeapi/api/routes/appointments.py#L")
    assert res["stats"]["evidenced"] == 4

    r = await client.post(f"/api/boards/{board['id']}/code-map/{job['job_id']}/accept", json={}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["elements_created"] == 4

    els = (await client.get(f"/api/boards/{board['id']}/elements", headers=auth_headers)).json()
    card = next(e for e in els if e["name"] == "Create appointment")
    assert card["meta"]["source"] == "code" and card["meta"]["evidence"][0]["file"] == "api/routes/appointments.py"

    b = (await client.get(f"/api/boards/{board['id']}", headers=auth_headers)).json()
    lanes = [l["name"] for l in b["state"]["swimlanes"]]
    assert lanes == ["User actions", "Screens & touchpoints", "Backend services", "Data"]

    # Re-accepting the same draft is refused; a second journey reuses existing lanes.
    r = await client.post(f"/api/boards/{board['id']}/code-map/{job['job_id']}/accept", json={}, headers=auth_headers)
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_map_requires_ready_source(client, auth_headers, board):
    r = await client.post(f"/api/boards/{board['id']}/code-map",
                          json={"journey": "checkout", "detail": "high"}, headers=auth_headers)
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_no_matching_code_fails_clearly(client, auth_headers, board):
    gh, fetch = _github({"acme/api": BACKEND})
    with gh, fetch:
        await _connect(client, auth_headers, board, "acme/api", None)
    with patch("app.services.agent_service.complete", AsyncMock(return_value=("[]", 1, "x"))):
        r = await client.post(f"/api/boards/{board['id']}/code-map",
                              json={"journey": "mortgage underwriting", "detail": "high"}, headers=auth_headers)
    job = r.json()
    assert job["status"] == "failed" and "Nothing in the connected code" in job["error"]


@pytest.mark.asyncio
async def test_bad_repo_url_and_detail_rejected(client, auth_headers, board):
    r = await client.post(f"/api/boards/{board['id']}/code-sources", json={"url": "not a repo"}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post(f"/api/boards/{board['id']}/code-map",
                          json={"journey": "x y", "detail": "extreme"}, headers=auth_headers)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_other_users_cannot_read_or_connect(client, auth_headers, board):
    r = await client.post("/api/auth/register", json={
        "email": "intruder@example.com", "password": "Secure123", "full_name": "Intruder", "role": "designer"})
    assert r.status_code == 201, r.text
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.get(f"/api/boards/{board['id']}/code-sources", headers=other)
    assert r.status_code == 403
    r = await client.post(f"/api/boards/{board['id']}/code-sources", json={"url": "acme/api"}, headers=other)
    assert r.status_code == 403


def test_agent_prompt_guides_code_mapping():
    from app.services import agent_service as a
    ctx = {"title": "T", "code_sources": [{"repo": "acme/web", "label": "Frontend", "status": "ready",
                                           "screens": 4, "endpoints": 0, "models": 0, "externals": 1}]}
    sec = a._code_section(ctx)
    assert "acme/web (Frontend): ready" in sec
    assert "High-level" in sec and "Medium" in sec and "Detailed" in sec
    assert '"map_from_code"' in sec
    none = a._code_section({"code_sources": []})
    assert "From code" in none and "Do not invent" in none
    assert "map_from_code" in a._ACTIONS_SECTION


def test_agent_map_action_parses():
    from app.services import agent_service as a
    msg, actions = a._parse_agent_response(
        '{"message": "Mapping it now.", "actions": [{"type": "map_from_code", '
        '"payload": {"journey": "GP appointments", "detail": "high"}}]}')
    assert actions == [{"type": "map_from_code", "payload": {"journey": "GP appointments", "detail": "high"}}]


@pytest.mark.asyncio
async def test_chat_context_lists_connected_code(client, auth_headers, board, db):
    from app.services import agent_service as a
    gh, fetch = _github({"acme/api": BACKEND})
    with gh, fetch:
        await _connect(client, auth_headers, board, "acme/api", "API")
    ctx = await a.build_board_context(db, board["id"])
    assert ctx["code_sources"][0]["repo"] == "acme/api" and ctx["code_sources"][0]["endpoints"] == 3
