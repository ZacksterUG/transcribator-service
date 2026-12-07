// Справочная реализация GET /api/async/job/{job_id} на Drogon (C++20, корутины): PostgreSQL через ORM-клиент Drogon, Redis через RedisClient.
// Логика: JWT (декодирование + роль transcriber) -> UUID-проверка -> Redis GET -> SELECT -> JSON -> асинхронный INSERT в аудит.
#include <drogon/drogon.h>
#include <drogon/nosql/RedisClient.h>
#include <trantor/utils/Logger.h>

#include <arpa/inet.h>
#include <netdb.h>

#include <algorithm>
#include <cstdlib>
#include <string>
#include <vector>

using namespace drogon;
using namespace drogon::nosql;

static const char *kSelect =
    "select status, mode, error_message from jobs.transcription_jobs where id = $1::text::uuid";
static const char *kInsert =
    "insert into audit.access_logs "
    "(user_id, token_id, username, action, ip_address, user_agent, status_code, request_path, request_method) "
    "values (nullif($1, '')::uuid, nullif($2, '')::uuid, nullif($3, ''), 'api.access', $4, nullif($5, ''), $6, $7, $8)";

static std::string env(const char *key, const char *fallback)
{
    const char *v = std::getenv(key);
    return (v && *v) ? v : fallback;
}

// RedisClient принимает только числовые IP, поэтому hostname резолвим один раз при старте
static std::string resolveHost(const std::string &host)
{
    addrinfo hints{};
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo *res = nullptr;
    if (getaddrinfo(host.c_str(), nullptr, &hints, &res) != 0 || !res)
        return host;
    char buf[INET_ADDRSTRLEN] = {0};
    inet_ntop(AF_INET, &reinterpret_cast<sockaddr_in *>(res->ai_addr)->sin_addr, buf, sizeof(buf));
    freeaddrinfo(res);
    return buf;
}

static bool isUuid(const std::string &s)
{
    if (s.size() != 36)
        return false;
    for (size_t i = 0; i < 36; i++)
    {
        char c = s[i];
        if (i == 8 || i == 13 || i == 18 || i == 23)
        {
            if (c != '-')
                return false;
        }
        else if (!std::isxdigit(static_cast<unsigned char>(c)))
            return false;
    }
    return true;
}

static std::string b64url(std::string_view in)
{
    std::string s(in);
    for (char &c : s)
    {
        if (c == '-')
            c = '+';
        else if (c == '_')
            c = '/';
    }
    while (s.size() % 4)
        s += '=';
    return utils::base64Decode(s);
}

struct Claims
{
    bool ok{false};
    std::string sub, jti, name;
    std::vector<std::string> roles;
};

static Claims decodeClaims(const HttpRequestPtr &req)
{
    Claims c;
    try
    {
        const std::string &auth = req->getHeader("authorization");
        if (auth.rfind("Bearer ", 0) != 0)
            return c;
        std::string_view a(auth);
        auto p1 = a.find('.');
        auto p2 = a.find('.', p1 == std::string_view::npos ? 0 : p1 + 1);
        if (p1 == std::string_view::npos || p2 == std::string_view::npos)
            return c;
        Json::Value root;
        Json::Reader reader;
        if (!reader.parse(b64url(a.substr(p1 + 1, p2 - p1 - 1)), root))
            return c;
        c.ok = true;
        c.sub = root.get("sub", "").asString();
        c.jti = root.get("jti", "").asString();
        c.name = root.get("preferred_username", "").asString();
        for (const auto &r : root["realm_access"]["roles"])
            c.roles.push_back(r.asString());
    }
    catch (const std::exception &)
    {
        c.ok = false;
    }
    return c;
}

static HttpResponsePtr json( HttpStatusCode status, const Json::Value &body)
{
    auto resp = HttpResponse::newHttpJsonResponse(body);
    resp->setStatusCode(status);
    return resp;
}

static Json::Value error(const std::string &message)
{
    Json::Value body;
    body["error"] = true;
    body["message"] = message;
    return body;
}

// Fire-and-forget: вставка в журнал аудита выполняется асинхронно и не влияет на время ответа
static void logAccess(const Claims &c, std::string ip, std::string ua, int status, std::string path,
                      std::string method)
{
    std::string sub = isUuid(c.sub) ? c.sub : "";
    std::string jti = isUuid(c.jti) ? c.jti : "";
    app().getDbClient()->execSqlAsync(
        kInsert,
        [](const orm::Result &) {},
        [](const orm::DrogonDbException &e) { LOG_ERROR << "access log: " << e.base().what(); },
        std::move(sub), std::move(jti), std::string(c.name),
        std::move(ip), std::move(ua), status, std::move(path), std::move(method));
}

Task<HttpResponsePtr> getJob(HttpRequestPtr req, std::string jobId)
{
    const std::string ip = req->peerAddr().toIp();
    const std::string ua = req->getHeader("user-agent");
    const std::string path = req->path();
    const std::string method = req->methodString();

    Claims c = decodeClaims(req);
    if (!c.ok)
    {
        Json::Value body;
        body["error"] = "unauthorized";
        body["message"] = "Authentication required";
        co_return json(k401Unauthorized, body);
    }
    if (std::find(c.roles.begin(), c.roles.end(), "transcriber") == c.roles.end())
    {
        logAccess(c, ip, ua, 403, path, method);
        Json::Value body;
        body["error"] = "forbidden";
        body["message"] = "Insufficient permissions";
        body["required_role"] = "transcriber";
        co_return json(k403Forbidden, body);
    }
    if (!isUuid(jobId))
        co_return json(k400BadRequest, error("invalid UUID"));

    try
    {
        auto redis = app().getRedisClient();
        RedisResult cached = co_await redis->execCommandCoro(
            "get %s", "transcriber:async:" + jobId + ":result_cache");
        if (!cached.isNil())
        {
            logAccess(c, ip, ua, 200, path, method);
            auto resp = HttpResponse::newHttpResponse();
            resp->setStatusCode(k200OK);
            resp->setContentTypeCode(CT_APPLICATION_JSON);
            resp->setBody(cached.asString());
            co_return resp;
        }

        orm::Result rows = co_await app().getDbClient()->execSqlCoro(kSelect, jobId);
        if (rows.size() == 0 || rows[0]["mode"].as<std::string>() != "async")
        {
            logAccess(c, ip, ua, 404, path, method);
            co_return json(k404NotFound, error("Job is not found with provided ID"));
        }
        logAccess(c, ip, ua, 200, path, method);

        const std::string status = rows[0]["status"].as<std::string>();
        Json::Value body;
        body["job_id"] = jobId;
        body["status"] = status;
        if (status == "failed")
        {
            body["error"] = true;
            body["message"] = rows[0]["error_message"].isNull() ? "" : rows[0]["error_message"].as<std::string>();
        }
        else if (status == "completed")
        {
            co_return json(k501NotImplemented, error("not implemented in reference"));
        }
        else
        {
            body["error"] = false;
        }
        co_return json(k200OK, body);
    }
    catch (const std::exception &e)
    {
        LOG_ERROR << "get job failed: " << e.what();
        co_return json(k500InternalServerError, error(e.what()));
    }
}

int main()
{
    app().setLogLevel(trantor::Logger::kWarn);
    app().addListener("0.0.0.0", 8080);
    app().createDbClient("postgres", env("PG_HOST", "db"),
                         static_cast<unsigned short>(std::stoi(env("PG_PORT", "5432"))), env("PG_DB", "transcription_db"),
                         env("PG_USER", "postgres"), env("PG_PASSWORD", "postgres"), 16);
    app().createRedisClient(resolveHost(env("REDIS_HOST", "redis")),
                            static_cast<unsigned short>(std::stoi(env("REDIS_PORT", "6379"))));
    app().registerHandler(
        "/api/async/job/{1}",
        [](HttpRequestPtr req, std::string jobId) { return getJob(std::move(req), std::move(jobId)); }, {Get});
    app().run();
}
