//! Справочная реализация GET /api/async/job/{job_id} на axum + tokio (deadpool-postgres, redis).
//! Логика: JWT (декодирование + роль transcriber) -> UUID-проверка -> Redis GET -> SELECT -> JSON -> асинхронный INSERT в аудит.
use std::{net::SocketAddr, sync::Arc};

use axum::{
    extract::{ConnectInfo, Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
    Json, Router,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use deadpool_postgres::{Manager, ManagerConfig, Pool, RecyclingMethod};
use redis::AsyncCommands;
use serde_json::{json, Value};
use tokio_postgres::NoTls;

const SELECT: &str = "select status, mode, error_message from jobs.transcription_jobs where id = $1::text::uuid";
const INSERT: &str = "insert into audit.access_logs \
     (user_id, token_id, username, action, ip_address, user_agent, status_code, request_path, request_method) \
     values ($1::text::uuid, $2::text::uuid, $3, $4, $5, $6, $7, $8, $9)";

struct App {
    pg: Pool,
    redis: redis::aio::ConnectionManager,
}
type Shared = Arc<App>;

fn env(key: &str, default: &str) -> String {
    std::env::var(key).unwrap_or_else(|_| default.to_string())
}

#[tokio::main]
async fn main() {
    let mut cfg = tokio_postgres::Config::new();
    cfg.host(env("PG_HOST", "db").as_str())
        .port(env("PG_PORT", "5432").parse().unwrap())
        .user(env("PG_USER", "postgres").as_str())
        .password(env("PG_PASSWORD", "postgres"))
        .dbname(env("PG_DB", "transcription_db").as_str());
    let mgr = Manager::from_config(cfg, NoTls, ManagerConfig { recycling_method: RecyclingMethod::Fast });
    let pg = Pool::builder(mgr).max_size(16).build().unwrap();

    let redis_url = format!("redis://{}:{}", env("REDIS_HOST", "redis"), env("REDIS_PORT", "6379"));
    let redis = redis::aio::ConnectionManager::new(redis::Client::open(redis_url).unwrap()).await.unwrap();

    let app = Router::new()
        .route("/api/async/job/{job_id}", get(get_job))
        .with_state(Arc::new(App { pg, redis }));
    let listener = tokio::net::TcpListener::bind("0.0.0.0:8080").await.unwrap();
    axum::serve(listener, app.into_make_service_with_connect_info::<SocketAddr>()).await.unwrap();
}

fn err(status: StatusCode, body: Value) -> Response {
    (status, Json(body)).into_response()
}

/// Декодирует payload JWT (без проверки подписи — как во всех справочных реализациях) и проверяет роль.
fn authorized(headers: &HeaderMap) -> Option<Value> {
    let token = headers.get("authorization")?.to_str().ok()?.strip_prefix("Bearer ")?;
    let payload = URL_SAFE_NO_PAD.decode(token.split('.').nth(1)?).ok()?;
    serde_json::from_slice(&payload).ok()
}

fn has_role(claims: &Value, role: &str) -> bool {
    claims
        .pointer("/realm_access/roles")
        .and_then(Value::as_array)
        .is_some_and(|roles| roles.iter().any(|r| r == role))
}

fn opt_uuid(v: Option<&str>) -> Option<String> {
    v.filter(|s| uuid::Uuid::parse_str(s).is_ok()).map(str::to_owned)
}

fn log_access(app: &Shared, claims: &Value, ip: String, ua: Option<String>, status: i32, path: String, method: String) {
    let user_id = opt_uuid(claims.get("sub").and_then(Value::as_str));
    let token_id = opt_uuid(claims.get("jti").and_then(Value::as_str));
    let username = claims.get("preferred_username").and_then(Value::as_str).filter(|s| !s.is_empty()).map(str::to_owned);
    let pg = app.pg.clone();
    tokio::spawn(async move {
        let Ok(conn) = pg.get().await else { return };
        let _ = conn
            .execute(
                INSERT,
                &[&user_id, &token_id, &username, &"api.access", &ip, &ua, &status, &path, &method],
            )
            .await;
    });
}

async fn get_job(
    State(app): State<Shared>,
    Path(job_id): Path<String>,
    method: axum::http::Method,
    headers: HeaderMap,
    ConnectInfo(addr): ConnectInfo<SocketAddr>,
) -> Response {
    let (ip, ua, path, method) = (
        addr.ip().to_string(),
        headers.get("user-agent").and_then(|v| v.to_str().ok()).map(str::to_owned),
        "/api/async/job/".to_owned() + &job_id,
        method.as_str().to_owned(),
    );
    let Some(claims) = authorized(&headers) else {
        return err(StatusCode::UNAUTHORIZED, json!({"error": "unauthorized", "message": "Authentication required"}));
    };
    if !has_role(&claims, "transcriber") {
        log_access(&app, &claims, ip, ua, 403, path, method);
        return err(StatusCode::FORBIDDEN, json!({"error": "forbidden", "message": "Insufficient permissions"}));
    }
    if uuid::Uuid::parse_str(&job_id).is_err() {
        return err(StatusCode::BAD_REQUEST, json!({"error": true, "message": "invalid UUID"}));
    }

    let mut redis = app.redis.clone();
    let cached: Option<Vec<u8>> = redis.get(format!("transcriber:async:{job_id}:result_cache")).await.unwrap_or(None);
    if let Some(body) = cached {
        log_access(&app, &claims, ip, ua, 200, path, method);
        return ([(axum::http::header::CONTENT_TYPE, "application/json")], body).into_response();
    }

    let Ok(conn) = app.pg.get().await else {
        return err(StatusCode::INTERNAL_SERVER_ERROR, json!({"error": true, "message": "pool exhausted"}));
    };
    let row = match conn.query_opt(SELECT, &[&job_id]).await {
        Ok(row) => row,
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, json!({"error": true, "message": e.to_string()})),
    };
    let Some(row) = row.filter(|r| r.get::<_, String>("mode") == "async") else {
        log_access(&app, &claims, ip, ua, 404, path, method);
        return err(StatusCode::NOT_FOUND, json!({"error": true, "message": "Job is not found with provided ID"}));
    };
    log_access(&app, &claims, ip, ua, 200, path, method);
    let status = row.get::<_, String>("status");
    match status.as_str() {
        "failed" => (
            StatusCode::OK,
            Json(json!({"job_id": job_id, "status": "failed", "error": true, "message": row.get::<_, Option<String>>("error_message")})),
        )
            .into_response(),
        "completed" => err(StatusCode::NOT_IMPLEMENTED, json!({"error": true, "message": "not implemented in reference"})),
        _ => (StatusCode::OK, Json(json!({"job_id": job_id, "status": status, "error": false}))).into_response(),
    }
}

