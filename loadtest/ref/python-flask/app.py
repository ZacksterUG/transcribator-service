"""Справочная реализация GET /api/async/job/{job_id} на Flask + gunicorn (gthread): psycopg3, redis-py.
Синхронный стек: запись в аудит уходит в очередь и пишется отдельным потоком.
"""
import base64
import json
import os
import queue
import sys
import threading
import uuid

import psycopg
import redis
from flask import Flask, jsonify, request
from psycopg_pool import ConnectionPool

PG = dict(host=os.environ["PG_HOST"], port=int(os.environ["PG_PORT"]), user=os.environ["PG_USER"],
          password=os.environ["PG_PASSWORD"], dbname=os.environ["PG_DB"])
SELECT = "select status, mode, error_message from jobs.transcription_jobs where id = %s"
INSERT = """insert into audit.access_logs
	(user_id, token_id, username, action, ip_address, user_agent, status_code, request_path, request_method)
	values (%s, %s, %s, %s, %s, %s, %s, %s, %s)"""

pool = ConnectionPool(kwargs=PG, min_size=2, max_size=16, open=False)
rdb = redis.Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
logq = queue.Queue(maxsize=50000)

app = Flask(__name__)


def start_writer() -> None:
    def writer():
        with psycopg.connect(**PG, autocommit=True) as conn:
            while True:
                row = logq.get()
                try:
                    conn.execute(INSERT, row)
                except Exception as e:  # pragma: no cover
                    print("access log:", e, file=sys.stderr)

    for _ in range(8):
        threading.Thread(target=writer, daemon=True).start()


def b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def claims():
    auth = request.headers.get("Authorization", "")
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


def log_access(c: dict, status: int) -> None:
    row = (uuid_or_none(c.get("sub")), uuid_or_none(c.get("jti")), c.get("preferred_username") or None,
           "api.access", request.remote_addr or "", request.headers.get("User-Agent"),
           status, request.path, request.method)
    try:
        logq.put_nowait(row)
    except queue.Full:
        pass


def deny(c, status, payload):
    log_access(c, status)
    return jsonify(payload), status


@app.get("/api/async/job/<job_id>")
def get_job(job_id: str):
    c = claims()
    if c is None:
        return jsonify({"error": "unauthorized", "message": "Authentication required"}), 401
    if "transcriber" not in (c.get("realm_access") or {}).get("roles", []):
        return deny(c, 403, {"error": "forbidden", "message": "Insufficient permissions", "required_role": "transcriber"})
    try:
        uuid.UUID(job_id)
    except ValueError:
        return jsonify({"error": True, "message": "invalid UUID"}), 400

    cached = rdb.get(f"transcriber:async:{job_id}:result_cache")
    if cached is not None:
        log_access(c, 200)
        return app.response_class(cached, mimetype="application/json")

    with pool.connection() as conn:
        cur = conn.execute(SELECT, (job_id,))
        row = cur.fetchone()
        cur.close()
    if row is None or row[1] != "async":
        return deny(c, 404, {"error": True, "message": "Job is not found with provided ID"})
    log_access(c, 200)
    if row[0] == "failed":
        return {"job_id": job_id, "status": "failed", "error": True, "message": row[2]}
    if row[0] == "completed":
        return jsonify({"error": True, "message": "not implemented in reference"}), 501
    return {"job_id": job_id, "status": row[0], "error": False}
