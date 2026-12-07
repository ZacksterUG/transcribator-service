"""Справочная реализация GET /api/async/job/{job_id} на FastAPI + uvicorn (asyncpg, redis).
Логика: JWT (декодирование + роль transcriber) -> UUID-проверка -> Redis GET -> SELECT -> JSON -> асинхронный INSERT в аудит.
"""
import asyncio
import base64
import json
import os
import uuid
from contextlib import asynccontextmanager

import asyncpg
import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

PG = dict(host=os.environ["PG_HOST"], port=int(os.environ["PG_PORT"]), user=os.environ["PG_USER"],
          password=os.environ["PG_PASSWORD"], database=os.environ["PG_DB"])
SELECT = "select status, mode, error_message from jobs.transcription_jobs where id = $1"
INSERT = """insert into audit.access_logs
	(user_id, token_id, username, action, ip_address, user_agent, status_code, request_path, request_method)
	values ($1, $2, $3, $4, $5, $6, $7, $8, $9)"""


def b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def claims_of(request: Request):
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return None
    try:
        return json.loads(b64url(auth[7:].split(".")[1]))
    except Exception:
        return None


def uuid_or_none(v):
    try:
        return uuid.UUID(v)
    except (ValueError, AttributeError, TypeError):
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pg = await asyncpg.create_pool(**PG, min_size=1, max_size=16)
    app.state.redis = aioredis.Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
    yield
    await app.state.pg.close()
    await app.state.redis.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def log_access(request: Request, c: dict, status: int) -> None:
    row = (uuid_or_none(c.get("sub")), uuid_or_none(c.get("jti")), c.get("preferred_username") or None,
           "api.access", request.client.host if request.client else "", request.headers.get("user-agent"),
           status, request.url.path, request.method)
    asyncio.create_task(app.state.pg.execute(INSERT, *row))


def deny(request: Request, c: dict, status: int, payload: dict) -> JSONResponse:
    log_access(request, c, status)
    return JSONResponse(payload, status_code=status)


@app.get("/api/async/job/{job_id}")
async def get_job(job_id: str, request: Request):
    c = claims_of(request)
    if c is None:
        return JSONResponse({"error": "unauthorized", "message": "Authentication required"}, status_code=401)
    if "transcriber" not in (c.get("realm_access") or {}).get("roles", []):
        return deny(request, c, 403, {"error": "forbidden", "message": "Insufficient permissions", "required_role": "transcriber"})
    try:
        uuid.UUID(job_id)
    except ValueError:
        return JSONResponse({"error": True, "message": "invalid UUID"}, status_code=400)

    cached = await request.app.state.redis.get(f"transcriber:async:{job_id}:result_cache")
    if cached is not None:
        log_access(request, c, 200)
        return Response(cached, media_type="application/json")

    row = await request.app.state.pg.fetchrow(SELECT, job_id)
    if row is None or row["mode"] != "async":
        return deny(request, c, 404, {"error": True, "message": "Job is not found with provided ID"})
    log_access(request, c, 200)
    if row["status"] == "failed":
        return {"job_id": job_id, "status": "failed", "error": True, "message": row["error_message"]}
    if row["status"] == "completed":
        return JSONResponse({"error": True, "message": "not implemented in reference"}, status_code=501)
    return {"job_id": job_id, "status": row["status"], "error": False}
