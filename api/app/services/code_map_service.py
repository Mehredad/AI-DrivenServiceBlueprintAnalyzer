"""
Code → blueprint: map one user journey from the connected code.

  1. Retrieve   — find the slice of the index that belongs to the journey
                  (keyword match on screens, routes, handlers, models; the AI
                  optionally adds related code words such as "booking", "slot"
                  for "GP appointments").
  2. Expand     — follow the links the index already knows: screen → API calls
                  → endpoints (across repos), endpoint → page it renders,
                  route file → imported services → models / third parties.
  3. Draft      — the AI turns that evidence pack into lanes, steps and cards
                  at the level of detail the user chose. Every card must cite
                  evidence ids; uncited cards are marked as assumptions.
  4. Validate   — unknown ids are dropped, citations become links to the exact
                  file and line on GitHub, and anything unsupported is flagged.
  5. Accept     — the draft is merged into the board (existing lanes/steps are
                  reused by name), recorded as one history commit.
"""
from __future__ import annotations

import json
import logging
import re
import string
import uuid
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Board, CodeMapJob, CodeSource, Element
from app.schemas import AgentCallError
from app.services import agent_service
from app.services import code_index as ci
from app.services.history_service import _element_snapshot, create_commit, record_change_event

log = logging.getLogger(__name__)

DETAIL_LEVELS = {
    "high": {
        "label": "High-level",
        "limits": {"screens": 15, "endpoints": 25, "calls": 30, "models": 12, "externals": 12},
        "rules": (
            "HIGH-LEVEL view for leaders and architects: 4–7 steps (journey stages, e.g. "
            "'Find', 'Book', 'Confirm', 'Manage'). Per cell, summarise: name the main screen(s), "
            "the backend capability (group related endpoints into one card, e.g. 'Appointments API'), "
            "the main data entities and third parties. Prefer fewer, broader cards; at most ~35 cards."
        ),
    },
    "medium": {
        "label": "Medium",
        "limits": {"screens": 30, "endpoints": 50, "calls": 60, "models": 20, "externals": 15},
        "rules": (
            "MEDIUM detail for service designers: 6–12 steps, roughly one per screen or user action. "
            "Show each screen, the endpoint(s) it calls (method + path), the data it reads or writes and "
            "any third party. At most ~70 cards."
        ),
    },
    "detailed": {
        "label": "Detailed",
        "limits": {"screens": 60, "endpoints": 120, "calls": 140, "models": 40, "externals": 25},
        "rules": (
            "DETAILED view for delivery teams: up to 20 steps. One card per endpoint, data entity and "
            "third-party call, including alternative and error paths you can see (validation failures, "
            "'not found', cancellations, retries). Add 'handoff' cards where work passes between "
            "systems or teams. At most ~140 cards."
        ),
    },
}

LANES = [
    ("User actions", "customer_actions", "customer_action"),
    ("Screens & touchpoints", "touchpoints", "touchpoint"),
    ("Backend services", "backstage_actions", "backstage_action"),
    ("Data", "data_flow", "data_flow"),
    ("Third parties & infrastructure", "systems", "system"),
]

ALLOWED_TYPES = {
    "customer_action", "physical_evidence", "frontstage_action", "backstage_action", "support_process",
    "moment_of_truth", "touchpoint", "system", "data_flow", "handoff", "risk", "opportunity",
    "pain_point", "ai_capability", "governance_checkpoint",
}

_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "for", "in", "on", "with", "my", "our", "user", "users",
    "journey", "flow", "process", "service", "page", "pages", "screen", "screens", "map", "populate",
    "side", "from", "into", "how", "do", "does", "can", "app", "application", "please", "all",
}


# ── 1–2. Retrieval ────────────────────────────────────────────────────────────

def _words(text: str) -> list[str]:
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "")
    return [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w]


def _stem(w: str) -> str:
    for suf in ("ments", "ment", "ings", "ing", "ions", "ion", "ies", "es", "s", "ed"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


class Terms:
    """The user's own words (core) weigh 3x the AI-suggested related words."""

    def __init__(self, journey: str, extra: list[str] | None = None):
        words = [w for w in _words(journey) if w not in _STOP and len(w) > 1]
        self.core = {_stem(w) for w in words}
        self.pairs = {(_stem(a), _stem(b)) for a, b in zip(words, words[1:])}
        self.extra = set()
        for e in extra or []:
            self.extra |= {_stem(w) for w in _words(e) if w not in _STOP and len(w) > 2}
        self.extra -= self.core

    def __bool__(self) -> bool:
        return bool(self.core or self.extra)


def journey_terms(journey: str, extra: list[str] | None = None) -> Terms:
    return Terms(journey, extra)


def _hit(t: str, toks: set[str]) -> bool:
    return t in toks or any(len(t) > 3 and x.startswith(t) for x in toks)


def _score(text: str, terms: Terms) -> int:
    seq = [_stem(w) for w in _words(text)]
    toks = set(seq)
    sc = 3 * sum(1 for t in terms.core if _hit(t, toks)) + sum(1 for t in terms.extra if _hit(t, toks))
    if any((a, b) in terms.pairs for a, b in zip(seq, seq[1:])):
        sc += 4  # the user's phrase appears as written ("one off", "repeat prescription")
    return sc


class Catalog:
    """All ready sources merged, with ids namespaced per repo (A:E3, B:S7)."""

    def __init__(self, sources: list[CodeSource]):
        self.sources = sources
        self.items: dict[str, dict] = {}
        self.by_src: list[tuple[str, CodeSource, ci.Index]] = []
        for i, src in enumerate(sources):
            tag = string.ascii_uppercase[i]
            idx = ci.Index.from_dict(src.index)
            self.by_src.append((tag, src, idx))
            for kind in ("screens", "endpoints", "api_calls", "models", "externals"):
                for it in getattr(idx, kind):
                    gid = f'{tag}:{it["id"]}'
                    self.items[gid] = {**it, "gid": gid, "kind": kind, "tag": tag, "src": src}
        all_eps = [v for v in self.items.values() if v["kind"] == "endpoints"]
        for c in (v for v in self.items.values() if v["kind"] == "api_calls"):
            own = [f'{c["tag"]}:{x}' for x in (c.get("endpoint_ids") or [])]
            if not own:  # frontend repo calling an API that lives in another connected repo
                own = [e["gid"] for e in ci.best_matches(c, [e for e in all_eps if e["tag"] != c["tag"]])]
            c["links"] = own

    def text_of(self, it: dict) -> str:
        return " ".join(str(it.get(k) or "") for k in
                        ("name", "route", "path", "handler", "template", "file", "via", "component"))

    def index(self, tag: str) -> ci.Index:
        return next(idx for t, _, idx in self.by_src if t == tag)

    def gid(self, tag: str, local_id: str) -> str:
        return f"{tag}:{local_id}"

    def reach_items(self, it: dict, kinds: tuple[str, ...]) -> list[dict]:
        idx = self.index(it["tag"])
        files = ci.file_reach(idx, it["file"], depth=2)
        return [v for v in self.items.values()
                if v["tag"] == it["tag"] and v["kind"] in kinds and v["file"] in files]


def select_evidence(cat: Catalog, terms: Terms, detail: str) -> dict[str, list[dict]]:
    lim = DETAIL_LEVELS[detail]["limits"]
    base = {gid: _score(cat.text_of(v), terms) for gid, v in cat.items.items()}
    # Cohesion: a file full of journey words (send.py for "send a message") is
    # a better signal than one stray match in a big shared file.
    per_file: dict[tuple[str, str], int] = {}
    for gid, v in cat.items.items():
        if base[gid] > 0:
            k = (v["tag"], v["file"])
            per_file[k] = per_file.get(k, 0) + base[gid]
    def final(gid: str, v: dict) -> float:
        b = base[gid]
        return b + min(per_file.get((v["tag"], v["file"]), 0), 30) / 6 if b > 0 else 0
    scored = sorted(((final(gid, v), v) for gid, v in cat.items.items()), key=lambda x: -x[0])
    picked: dict[str, dict] = {}

    def take(v: dict) -> None:
        picked.setdefault(v["gid"], v)

    for sc, v in scored:
        if sc <= 0:
            break
        if v["kind"] in ("screens", "endpoints", "models", "api_calls"):
            take(v)

    # Expand along known links.
    for v in list(picked.values()):
        if v["kind"] == "screens":
            # calls made by the page component (and the hooks/services it imports)
            if v.get("component_file"):
                files = ci.file_reach(cat.index(v["tag"]), v["component_file"], depth=2)
            elif v.get("route") is None or v.get("template"):
                files = {v["file"]}   # page defined in its own file (server view, native screen)
            else:
                files = set()         # a central router file: don't pull every call in it
            for c in (x for x in cat.items.values() if x["kind"] == "api_calls" and x["tag"] == v["tag"]
                      and x["file"] in files):
                take(c)
            for e in (x for x in cat.items.values() if x["kind"] == "endpoints"
                      and v["id"] in (x.get("renders") or []) and x["tag"] == v["tag"]):
                take(e)
    for v in list(picked.values()):
        if v["kind"] == "api_calls":
            for gid in v.get("links") or []:
                take(cat.items[gid])
    for v in list(picked.values()):
        if v["kind"] == "endpoints":
            for r in v.get("renders") or []:
                take(cat.items[cat.gid(v["tag"], r)])
            for x in cat.reach_items(v, ("models", "externals")):
                take(x)

    out: dict[str, list[dict]] = {k: [] for k in ("screens", "endpoints", "api_calls", "models", "externals")}
    rank = {v["gid"]: sc for sc, v in scored}
    for v in sorted(picked.values(), key=lambda v: -rank.get(v["gid"], 0)):
        out[v["kind"]].append(v)
    caps = {"screens": lim["screens"], "endpoints": lim["endpoints"], "api_calls": lim["calls"],
            "models": lim["models"], "externals": lim["externals"]}
    seen_ext: set[str] = set()
    out["externals"] = [x for x in out["externals"] if not (x["name"] in seen_ext or seen_ext.add(x["name"]))]
    seen_call: set[tuple] = set()
    out["api_calls"] = [c for c in out["api_calls"]
                        if not ((k := (c["tag"], c["method"], ci.norm_path(c["path"]))) in seen_call
                                or seen_call.add(k))]
    return {k: v[: caps[k]] for k, v in out.items()}


def _evidence_lines(cat: Catalog, ev: dict[str, list[dict]]) -> str:
    lines: list[str] = []
    for s in ev["screens"]:
        lines.append(f'[{s["gid"]}] SCREEN "{s["name"]}"' + (f' route={s["route"]}' if s.get("route") else "")
                     + (f' component={s["component_file"]}' if s.get("component_file") else "")
                     + (f' template={s["template"]}' if s.get("template") else "") + f' @ {s["file"]}:{s["line"]}')
    for e in ev["endpoints"]:
        extra = ""
        if e.get("handler"):
            extra += f' handler={e["handler"]}'
        if e.get("renders"):
            extra += " renders=" + ",".join(f'{e["tag"]}:{r}' for r in e["renders"])
        lines.append(f'[{e["gid"]}] ENDPOINT {e["method"]} {e["path"]}{extra} @ {e["file"]}:{e["line"]}')
    for c in ev["api_calls"]:
        to = (" -> " + ",".join(c["links"])) if c.get("links") else " -> (no matching endpoint found)"
        lines.append(f'[{c["gid"]}] CALL {c["method"]} {c["path"]} from {c["file"]}:{c["line"]}{to}')
    for m in ev["models"]:
        lines.append(f'[{m["gid"]}] DATA "{m["name"]}" @ {m["file"]}:{m["line"]}')
    for x in ev["externals"]:
        lines.append(f'[{x["gid"]}] THIRD-PARTY "{x["name"]}" via {x.get("via")} @ {x["file"]}:{x["line"]}')
    return "\n".join(lines)


def _overview(cat: Catalog) -> str:
    parts = []
    for tag, src, idx in cat.by_src:
        s = ci.summary(idx)
        parts.append(f'Repo {tag} = {src.repo}@{(src.commit_sha or "")[:7]}'
                     + (f' ("{src.label}")' if src.label else "")
                     + f': {s["screens"]} screens, {s["endpoints"]} endpoints, {s["models"]} data entities, '
                       f'{s["externals"]} third parties')
    return "\n".join(parts)


# ── 3. Draft ──────────────────────────────────────────────────────────────────

_SYSTEM = """You are a senior service designer who reads code. You turn evidence extracted from a
real codebase into a service blueprint for ONE user journey.

Output ONLY JSON (no markdown) with this schema:
{
  "title": string,
  "summary": string,                       // 2-3 sentences: what the journey does end to end
  "steps": [{"name": string, "description": string}],      // in the order the user experiences them
  "elements": [{
      "lane": "User actions" | "Screens & touchpoints" | "Backend services" | "Data" | "Third parties & infrastructure",
      "step": string,                      // must equal a steps[].name
      "type": one of customer_action, touchpoint, frontstage_action, backstage_action, support_process,
              system, data_flow, handoff, risk, pain_point, opportunity, moment_of_truth,
      "name": string,                      // short, plain English (e.g. "Choose a time slot")
      "notes": string,                     // what happens, in plain English; technical detail in brackets
      "evidence": [string],                // ids like "A:E12" from the evidence list
      "confidence": "evidenced" | "inferred"
  }],
  "gaps": [string]                         // questions the team must confirm (what the code cannot show)
}

Rules — accuracy matters more than completeness:
- Use ONLY the evidence list. Never invent screens, endpoints, systems, team names, numbers or policies.
- Every card outside "User actions" MUST cite at least one evidence id and be "evidenced".
- "User actions" cards describe what the person does; cite the screen they do it on. If you infer an
  action with no screen, mark it "inferred".
- If the journey needs a step the code does not show (e.g. a human review, a phone call, an offline
  letter), do NOT invent it as fact: add it to "gaps" instead.
- Ignore evidence that is clearly unrelated to this journey.
- Calls marked "(no matching endpoint found)" go to a backend that is not connected: show them as a
  Third parties & infrastructure card and add a gap asking which system serves them.
- Name cards for designers, not developers ("Check slot availability", not "GET /slots"); put the
  method/path or entity name in notes.
"""


def _parse_json(text: str) -> Optional[dict]:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


async def _expand_terms(journey: str) -> list[str]:
    """Ask a fast model for code words related to the journey. Never fatal."""
    try:
        text, _, _ = await agent_service.complete(
            "You list words developers use in code for a user journey. Reply with ONLY a JSON array of "
            "up to 15 lowercase single words or short identifiers (nouns and verbs).",
            f"Journey: {journey}", max_tokens=300)
        arr = json.loads(re.search(r"\[.*\]", text, re.S).group(0))
        return [str(x) for x in arr][:15]
    except Exception as exc:  # noqa: BLE001 — expansion is a bonus, not a requirement
        log.info("Term expansion skipped: %s", exc)
        return []


def _link_for(it: dict) -> str:
    src: CodeSource = it["src"]
    return f'https://github.com/{src.repo}/blob/{src.commit_sha}/{it["file"]}#L{it["line"]}'


def validate_draft(draft: dict, cat: Catalog, allowed_ids: set[str]) -> dict:
    """Enforce the citation rules and attach file/line links to every card."""
    steps = [s for s in (draft.get("steps") or []) if isinstance(s, dict) and s.get("name")][:25]
    step_names = {s["name"] for s in steps}
    lane_names = {name for name, _, _ in LANES}
    lane_default_type = {name: et for name, _, et in LANES}
    gaps = [str(g) for g in (draft.get("gaps") or []) if g][:20]
    elements = []
    for el in draft.get("elements") or []:
        if not isinstance(el, dict) or not el.get("name"):
            continue
        lane = el.get("lane") if el.get("lane") in lane_names else "Backend services"
        step = el.get("step") if el.get("step") in step_names else (steps[0]["name"] if steps else None)
        if not step:
            continue
        ev_ids = [e for e in (el.get("evidence") or []) if isinstance(e, str) and e in allowed_ids]
        dropped = [e for e in (el.get("evidence") or []) if isinstance(e, str) and e not in allowed_ids]
        confidence = "evidenced" if ev_ids else "inferred"
        if lane != "User actions" and not ev_ids:
            # An uncited system/data/third-party claim is exactly what we must not present as fact.
            gaps.append(f'Unconfirmed: "{el["name"]}" ({lane}) — not found in the code.')
            continue
        etype = el.get("type") if el.get("type") in ALLOWED_TYPES else lane_default_type[lane]
        evidence = [{
            "id": gid, "repo": cat.items[gid]["src"].repo, "file": cat.items[gid]["file"],
            "line": cat.items[gid]["line"], "url": _link_for(cat.items[gid]),
            "what": _evidence_label(cat.items[gid]),
        } for gid in ev_ids[:6]]
        elements.append({
            "swimlane_name": lane, "step_name": step, "type": etype,
            "name": str(el["name"])[:200], "notes": (str(el.get("notes") or "")[:2000] or None),
            "confidence": confidence, "evidence": evidence,
            **({"dropped_evidence": dropped} if dropped else {}),
        })
    used_lanes = {e["swimlane_name"] for e in elements}
    return {
        "title": str(draft.get("title") or "")[:200],
        "summary": str(draft.get("summary") or "")[:1500],
        "swimlanes": [{"name": n, "lane_type": lt, "order": i} for i, (n, lt, _) in enumerate(LANES) if n in used_lanes],
        "steps": [{"name": s["name"][:200], "description": str(s.get("description") or "")[:500], "order": i}
                  for i, s in enumerate(steps)],
        "elements": elements[:200],
        "gaps": gaps,
        "stats": {
            "cards": len(elements),
            "evidenced": sum(1 for e in elements if e["confidence"] == "evidenced"),
            "inferred": sum(1 for e in elements if e["confidence"] == "inferred"),
        },
    }


def _evidence_label(it: dict) -> str:
    k = it["kind"]
    if k == "screens":
        return f'Screen: {it["name"]}'
    if k == "endpoints":
        return f'{it["method"]} {it["path"]}'
    if k == "api_calls":
        return f'Call {it["method"]} {it["path"]}'
    if k == "models":
        return f'Data: {it["name"]}'
    return f'Third party: {it["name"]}'


async def map_journey(
    db: AsyncSession, board_id: str, user_id: str, journey: str, detail: str,
    source_ids: Optional[list[str]] = None,
) -> CodeMapJob:
    if detail not in DETAIL_LEVELS:
        raise HTTPException(422, "detail must be one of: high, medium, detailed")
    q = select(CodeSource).where(CodeSource.board_id == board_id, CodeSource.status == "ready")
    sources = list((await db.execute(q.order_by(CodeSource.created_at))).scalars().all())
    if source_ids:
        sources = [s for s in sources if str(s.id) in set(source_ids)]
    if not sources:
        raise HTTPException(409, "Connect a repository and wait for indexing to finish first.")

    cat = Catalog(sources)
    terms = journey_terms(journey, await _expand_terms(journey))
    ev = select_evidence(cat, terms, detail) if terms else {k: [] for k in
                                                           ("screens", "endpoints", "api_calls", "models", "externals")}
    n_ev = sum(len(v) for v in ev.values())

    job = CodeMapJob(board_id=board_id, user_id=user_id, journey=journey[:500], detail=detail,
                     status="processing")
    db.add(job)
    await db.flush()

    if n_ev == 0:
        job.status = "failed"
        job.error = ("Nothing in the connected code matched this journey. Try the words the product uses "
                     "(for example 'booking' instead of 'appointments').")
        return job

    allowed = {v["gid"] for vs in ev.values() for v in vs}
    msg = (
        f"Journey to map: {journey}\n"
        f"Level of detail: {DETAIL_LEVELS[detail]['rules']}\n\n"
        f"Connected code:\n{_overview(cat)}\n\n"
        f"Evidence list (id, kind, details, file:line):\n{_evidence_lines(cat, ev)}"
    )
    try:
        text, tokens, provider = await agent_service.complete(_SYSTEM, msg, prefer_large=True)
    except AgentCallError as exc:
        job.status = "failed"
        job.error = exc.error.user_message
        return job

    draft = _parse_json(text)
    if draft is None:
        job.status = "failed"
        job.error = "The AI returned an unreadable draft. Please try again."
        job.token_count = tokens
        return job

    result = validate_draft(draft, cat, allowed)
    result["journey"] = journey
    result["detail"] = detail
    result["sources"] = [{"repo": s.repo, "commit": s.commit_sha, "label": s.label} for s in sources]
    result["provider"] = provider
    result["evidence_considered"] = n_ev
    job.result = result
    job.token_count = tokens
    job.status = "done" if result["elements"] else "failed"
    if not result["elements"]:
        job.error = "The AI could not ground any cards in the code for this journey."
    log.info("Code map %s: %s (%s) → %d cards via %s", job.id, journey, detail,
             len(result["elements"]), provider)
    return job


# ── 5. Accept (merge into the board) ──────────────────────────────────────────

async def get_job(db: AsyncSession, board_id: str, job_id: str) -> CodeMapJob:
    job = (await db.execute(select(CodeMapJob).where(
        CodeMapJob.id == job_id, CodeMapJob.board_id == board_id))).scalar_one_or_none()
    if not job:
        raise HTTPException(404, "Mapping job not found.")
    return job


async def accept_job(db: AsyncSession, board_id: str, job_id: str, user_id: str,
                     edits: Optional[dict] = None) -> dict:
    job = await get_job(db, board_id, job_id)
    if job.status != "done":
        raise HTTPException(409, f"Cannot accept a mapping with status '{job.status}'.")
    data = edits or job.result or {}

    board = (await db.execute(select(Board).where(Board.id == board_id))).scalar_one_or_none()
    if not board:
        raise HTTPException(404, "Board not found.")
    state = dict(board.state or {})
    lanes = list(state.get("swimlanes") or [])
    steps = list(state.get("steps") or [])

    lane_ids = {l["name"].strip().lower(): l["id"] for l in lanes}
    for l in data.get("swimlanes", []):
        key = l["name"].strip().lower()
        if key not in lane_ids:
            nid = str(uuid.uuid4())
            lanes.append({"id": nid, "name": l["name"], "order": len(lanes), "lane_type": l.get("lane_type")})
            lane_ids[key] = nid
    step_ids = {s["name"].strip().lower(): s["id"] for s in steps}
    for s in data.get("steps", []):
        key = s["name"].strip().lower()
        if key not in step_ids:
            nid = str(uuid.uuid4())
            steps.append({"id": nid, "name": s["name"], "order": len(steps)})
            step_ids[key] = nid

    board.state = {**state, "swimlanes": lanes, "steps": steps}
    board.version = (board.version or 0) + 1
    if data.get("title") and board.title in ("Untitled Blueprint", "Untitled", "New Blueprint"):
        board.title = data["title"][:500]

    commit = await create_commit(db, board_id, user_id, "agent",
                                 f'Mapped "{job.journey}" from code ({DETAIL_LEVELS[job.detail]["label"]})')
    created = 0
    for el in data.get("elements", []):
        row = Element(
            board_id=board_id,
            swimlane_id=lane_ids.get(el["swimlane_name"].strip().lower()),
            step_id=step_ids.get(el["step_name"].strip().lower()),
            type=el.get("type") or "touchpoint", name=el["name"][:200], notes=el.get("notes"),
            status="draft",
            meta={"source": "code", "journey": job.journey, "confidence": el.get("confidence", "evidenced"),
                  "evidence": el.get("evidence", [])},
            created_by_user_id=user_id, created_by_actor="agent",
            updated_by_user_id=user_id, updated_by_actor="agent",
        )
        db.add(row)
        await db.flush()
        await record_change_event(db, board_id, user_id, "agent", "element", str(row.id), "create",
                                  None, _element_snapshot(row), commit_id=str(commit.id))
        created += 1

    job.status = "accepted"
    await db.flush()
    return {"success": True, "board_id": board_id, "elements_created": created,
            "swimlanes": len(lanes), "steps": len(steps)}
