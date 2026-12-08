"""
Code sources — connect a GitHub repo to a board and index it in batches.

Flow (works within serverless time limits, any repo size):
  1. create_source()  — 3 GitHub API calls: repo info, commit SHA, full file
                        tree. Picks code files that matter, highest priority
                        first, and stores them as a queue.
  2. advance()        — fetches the next batch of files from
                        raw.githubusercontent.com (not API-rate-limited) and
                        indexes them, within a time budget. The client calls
                        it repeatedly and shows progress until status=ready.

Public repos work with no setup. Set GITHUB_TOKEN on the server to raise the
GitHub API limit (60 → 5,000 requests/hour) and to read private repos that
token can access.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import CodeSource
from app.services import code_index as ci

log = logging.getLogger(__name__)
settings = get_settings()

MAX_FILES        = 2_000   # per repo; highest-priority files first
BATCH_TIME_S     = 8.0     # per advance() call — safe under serverless limits
FETCH_CONCURRENCY = 16
MAX_SOURCES_PER_BOARD = 6

_GH_API = "https://api.github.com"
_GH_RAW = "https://raw.githubusercontent.com"
_REPO_RX = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(?:tree|blob)/([^?#]+?))?/?(?:[?#].*)?$"
)


def parse_repo(url: str) -> tuple[str, str, Optional[str]]:
    m = _REPO_RX.match(url.strip())
    if not m or m.group(1).lower() in ("http:", "https:"):
        raise HTTPException(422, "Enter a GitHub repository, e.g. https://github.com/owner/repo")
    return m.group(1), m.group(2), m.group(3)


def _headers() -> dict:
    h = {"Accept": "application/vnd.github+json", "User-Agent": "BlueprintAI"}
    if settings.github_token:
        h["Authorization"] = f"Bearer {settings.github_token}"
    return h


async def _gh(client: httpx.AsyncClient, path: str) -> dict:
    r = await client.get(f"{_GH_API}{path}", headers=_headers())
    if r.status_code == 404:
        raise HTTPException(404, "Repository not found. If it is private, it needs a server GITHUB_TOKEN with access.")
    if r.status_code in (403, 429):
        raise HTTPException(429, "GitHub rate limit reached. Try again in a few minutes.")
    r.raise_for_status()
    return r.json()


def source_out(src: CodeSource) -> dict:
    idx = ci.Index.from_dict(src.index)
    total = src.total_files or 0
    remaining = len(src.queue or [])
    return {
        "id": str(src.id), "repo": src.repo, "ref": src.ref, "commit_sha": src.commit_sha,
        "label": src.label, "status": src.status, "error": src.error,
        "progress": {"done": total - remaining, "total": total},
        "summary": ci.summary(idx),
    }


async def create_source(
    db: AsyncSession, board_id: str, user_id: str, url: str, label: Optional[str] = None,
) -> CodeSource:
    owner, name, ref = parse_repo(url)
    existing = (await db.execute(select(CodeSource).where(CodeSource.board_id == board_id))).scalars().all()
    if len(existing) >= MAX_SOURCES_PER_BOARD:
        raise HTTPException(409, f"A board can connect up to {MAX_SOURCES_PER_BOARD} repositories.")

    async with httpx.AsyncClient(timeout=20.0) as client:
        info = await _gh(client, f"/repos/{owner}/{name}")
        ref = ref or info.get("default_branch") or "main"
        commit = await _gh(client, f"/repos/{owner}/{name}/commits/{ref}")
        sha = commit["sha"]
        tree = await _gh(client, f"/repos/{owner}/{name}/git/trees/{sha}?recursive=1")

    files = [(t["path"], t.get("size")) for t in tree.get("tree", []) if t.get("type") == "blob"]
    cands = [p for p, size in files if ci.is_candidate(p, size)]
    cands.sort(key=lambda p: (-ci.priority(p), p.count("/"), p))
    cands = cands[:MAX_FILES]
    if not cands:
        raise HTTPException(422, "No application code found in this repository.")

    src = CodeSource(
        board_id=board_id, user_id=user_id, repo=f"{owner}/{name}", ref=ref, commit_sha=sha,
        label=(label or "").strip()[:100] or None, status="indexing",
        queue=cands, total_files=len(cands),
        index={**ci.Index().to_dict(), "paths": cands, "truncated": bool(tree.get("truncated")),
               "private": bool(info.get("private"))},
    )
    db.add(src)
    await db.flush()
    log.info("Code source %s: %s@%s, %d candidate files", src.id, src.repo, sha[:7], len(cands))
    return src


async def _fetch(client: httpx.AsyncClient, sem: asyncio.Semaphore, repo: str, sha: str, path: str,
                 private: bool = False) -> Optional[str]:
    # The token is only sent for private repos: public raw files need no auth.
    headers = {"User-Agent": "BlueprintAI"}
    if private and settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    async with sem:
        try:
            r = await client.get(f"{_GH_RAW}/{repo}/{sha}/{path}", headers=headers)
            if r.status_code != 200:
                return None
            return r.content[: ci.MAX_FILE_BYTES].decode("utf-8", errors="ignore")
        except httpx.HTTPError:
            return None


async def advance(db: AsyncSession, src: CodeSource, time_budget: float = BATCH_TIME_S) -> CodeSource:
    """Fetch + index the next files until the time budget runs out."""
    if src.status != "indexing":
        return src
    queue = list(src.queue or [])
    idx_dict = dict(src.index or {})
    idx = ci.Index.from_dict(idx_dict)
    known = set(idx_dict.get("paths") or [])
    started = time.monotonic()
    sem = asyncio.Semaphore(FETCH_CONCURRENCY)

    async with httpx.AsyncClient(timeout=15.0) as client:
        while queue and time.monotonic() - started < time_budget:
            batch, queue = queue[:FETCH_CONCURRENCY * 2], queue[FETCH_CONCURRENCY * 2:]
            texts = await asyncio.gather(*[_fetch(client, sem, src.repo, src.commit_sha, p,
                                                  bool(idx_dict.get("private"))) for p in batch])
            for path, text in zip(batch, texts):
                if text is not None:
                    try:
                        ci.index_file(idx, path, text, known)
                    except Exception as exc:  # one odd file must never stop the repo
                        log.warning("Index failed for %s: %s", path, exc)

    if not queue:
        ci.link(idx)
        src.status = "ready"
    src.queue = queue
    src.index = {**idx.to_dict(), **{k: idx_dict.get(k) for k in ("paths", "truncated", "private")}}
    await db.flush()
    return src


async def get_source(db: AsyncSession, board_id: str, source_id: str) -> CodeSource:
    src = (await db.execute(select(CodeSource).where(
        CodeSource.id == source_id, CodeSource.board_id == board_id))).scalar_one_or_none()
    if not src:
        raise HTTPException(404, "Code source not found.")
    return src


async def list_sources(db: AsyncSession, board_id: str) -> list[CodeSource]:
    return list((await db.execute(select(CodeSource).where(CodeSource.board_id == board_id)
                                  .order_by(CodeSource.created_at))).scalars().all())
