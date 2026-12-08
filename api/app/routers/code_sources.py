"""
Code-to-blueprint routes.

POST   /api/boards/{id}/code-sources                 connect a GitHub repo (starts indexing)
POST   /api/boards/{id}/code-sources/{sid}/advance   index the next batch (call until status=ready)
GET    /api/boards/{id}/code-sources                 list connected repos + progress
DELETE /api/boards/{id}/code-sources/{sid}           disconnect a repo

POST   /api/boards/{id}/code-map                     draft one journey from the code
GET    /api/boards/{id}/code-map/{job_id}            fetch a draft
POST   /api/boards/{id}/code-map/{job_id}/accept     merge the draft into the board
DELETE /api/boards/{id}/code-map/{job_id}            discard a draft
"""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.limiter import limiter
from app.middleware.auth_middleware import get_current_user
from app.models import User
from app.schemas import CodeMapAccept, CodeMapRequest, CodeSourceCreate
from app.services import code_map_service, code_source_service
from app.services.board_service import assert_board_access

router = APIRouter(prefix="/api/boards", tags=["code"])


def _job_out(job) -> dict:
    return {"job_id": str(job.id), "status": job.status, "journey": job.journey,
            "detail": job.detail, "result": job.result, "error": job.error}


@router.get("/{board_id}/code-sources")
async def list_sources(board_id: str, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id)
    return [code_source_service.source_out(s) for s in await code_source_service.list_sources(db, board_id)]


@router.post("/{board_id}/code-sources", status_code=201)
@limiter.limit("10/minute")
async def connect_source(request: Request, board_id: str, body: CodeSourceCreate,
                         user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id, require_role="editor")
    src = await code_source_service.create_source(db, board_id, user.id, body.url, body.label)
    await db.commit()
    return code_source_service.source_out(src)


@router.post("/{board_id}/code-sources/{source_id}/advance")
@limiter.limit("120/minute")
async def advance_source(request: Request, board_id: str, source_id: str,
                         user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id, require_role="editor")
    src = await code_source_service.get_source(db, board_id, source_id)
    await code_source_service.advance(db, src)
    await db.commit()
    return code_source_service.source_out(src)


@router.delete("/{board_id}/code-sources/{source_id}", status_code=204)
async def delete_source(board_id: str, source_id: str, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id, require_role="editor")
    src = await code_source_service.get_source(db, board_id, source_id)
    await db.delete(src)
    await db.commit()


@router.post("/{board_id}/code-map")
@limiter.limit("10/minute")
async def map_journey(request: Request, board_id: str, body: CodeMapRequest,
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id, require_role="editor")
    job = await code_map_service.map_journey(db, board_id, user.id, body.journey, body.detail,
                                             body.source_ids)
    await db.commit()
    return _job_out(job)


@router.get("/{board_id}/code-map/{job_id}")
async def get_map(board_id: str, job_id: str, user: User = Depends(get_current_user),
                  db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id)
    return _job_out(await code_map_service.get_job(db, board_id, job_id))


@router.post("/{board_id}/code-map/{job_id}/accept")
async def accept_map(board_id: str, job_id: str, body: CodeMapAccept,
                     user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id, require_role="editor")
    out = await code_map_service.accept_job(db, board_id, job_id, user.id, body.edits)
    await db.commit()
    return out


@router.delete("/{board_id}/code-map/{job_id}", status_code=204)
async def discard_map(board_id: str, job_id: str, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    await assert_board_access(db, board_id, user.id, require_role="editor")
    job = await code_map_service.get_job(db, board_id, job_id)
    await db.delete(job)
    await db.commit()
