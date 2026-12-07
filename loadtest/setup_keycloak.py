"""Готовит Keycloak для теста: realm, клиент, роль transcriber, пользователь; печатает access_token.
Запуск (stdlib only): docker run --rm --network gobench_default -v "$PWD/setup_keycloak.py:/s.py:ro" python:3.12-slim python /s.py
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KC = "http://keycloak:8080"
REALM, CLIENT, USER, PASS, ROLE = "bench", "bench", "bench", "bench", "transcriber"


def req(method, url, data=None, token=None, form=False):
    headers = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
    r = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def ok(step, status, body, good=(200, 201, 204)):
    if status not in good:
        sys.exit(f"{step}: HTTP {status} {body[:300]!r}")


def main():
    for _ in range(90):
        try:
            if req("GET", f"{KC}/realms/master/.well-known/openid-configuration")[0] == 200:
                break
        except Exception:
            pass
        time.sleep(2)
    else:
        sys.exit("keycloak is not ready")

    s, b = req("POST", f"{KC}/realms/master/protocol/openid-connect/token",
               dict(grant_type="password", client_id="admin-cli", username="admin", password="admin"), form=True)
    ok("admin token", s, b)
    admin = json.loads(b)["access_token"]

    s, b = req("POST", f"{KC}/admin/realms", {"realm": REALM, "enabled": True}, admin)
    ok("create realm", s, b, good=(201, 409))
    s, b = req("POST", f"{KC}/admin/realms/{REALM}/clients",
               {"clientId": CLIENT, "publicClient": True, "directAccessGrantsEnabled": True,
                "standardFlowEnabled": False, "protocol": "openid-connect"}, admin)
    ok("create client", s, b, good=(201, 409))
    s, b = req("POST", f"{KC}/admin/realms/{REALM}/roles", {"name": ROLE}, admin)
    ok("create role", s, b, good=(201, 409))
    s, b = req("GET", f"{KC}/admin/realms/{REALM}/roles/{ROLE}", token=admin)
    ok("get role", s, b)
    role = json.loads(b)

    s, b = req("POST", f"{KC}/admin/realms/{REALM}/users",
               {"username": USER, "enabled": True, "emailVerified": True, "email": "bench@example.com",
                "firstName": "Bench", "lastName": "User"}, admin)
    ok("create user", s, b, good=(201, 409))
    s, b = req("GET", f"{KC}/admin/realms/{REALM}/users?username={USER}&exact=true", token=admin)
    ok("find user", s, b)
    uid = json.loads(b)[0]["id"]

    s, b = req("PUT", f"{KC}/admin/realms/{REALM}/users/{uid}/reset-password",
               {"type": "password", "value": PASS, "temporary": False}, admin)
    ok("set password", s, b)
    s, b = req("PUT", f"{KC}/admin/realms/{REALM}/users/{uid}",
               {"requiredActions": [], "email": "bench@example.com", "emailVerified": True}, admin)
    ok("clear required actions", s, b)
    s, b = req("POST", f"{KC}/admin/realms/{REALM}/users/{uid}/role-mappings/realm", [role], admin)
    ok("map role", s, b)

    s, b = req("POST", f"{KC}/realms/{REALM}/protocol/openid-connect/token",
               dict(grant_type="password", client_id=CLIENT, username=USER, password=PASS), form=True)
    ok("user token", s, b)
    print(json.loads(b)["access_token"])


if __name__ == "__main__":
    main()
