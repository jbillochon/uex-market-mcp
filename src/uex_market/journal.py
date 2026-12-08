"""Full request journal and fair-use quota for the public MCP connectors.

Every POST to the MCP endpoint is written as one JSON line: time, client
address (X-Forwarded-For), user agent, the JSON-RPC request and the JSON
response, status and duration. Other POST routes (OAuth facade: /register,
/token...) are logged without their bodies, so no secret lands in the file.
The Authorization header is never logged.

Files: <dir>/<service>-YYYY-MM-DD.jsonl (UTC), kept RETENTION_DAYS days.
Quota: at most DAILY_QUOTA tools/call per client address and UTC day; Claude
and ChatGPT connectors share their vendors' egress addresses, which are exempt.
"""
from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import os
import time

LOG_DIR = os.environ.get("MCP_JOURNAL_DIR", "/var/log/cavalera-mcp")
RETENTION_DAYS = int(os.environ.get("MCP_JOURNAL_DAYS", "30"))
DAILY_QUOTA = int(os.environ.get("MCP_DAILY_QUOTA", "3000"))
MAX_BODY = 2_000_000
SHARED_EGRESS = [ipaddress.ip_network(n) for n in os.environ.get(
    "MCP_QUOTA_EXEMPT", "160.79.104.0/21,127.0.0.0/8").split(",") if n.strip()]


def _client(scope, headers):
    xff = headers.get("x-forwarded-for", "")
    ip = xff.split(",")[0].strip() if xff else ""
    if not ip and scope.get("client"):
        ip = scope["client"][0]
    return ip


def _exempt(ip):
    try:
        a = ipaddress.ip_address(ip)
        return any(a in n for n in SHARED_EGRESS)
    except ValueError:
        return False


def _decode(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return raw[:MAX_BODY].decode("utf-8", "replace")


def _tool_calls(req):
    items = req if isinstance(req, list) else [req]
    return sum(1 for r in items if isinstance(r, dict) and r.get("method") == "tools/call")


class Journal:
    def __init__(self, app, service, mcp_path="/mcp"):
        self.app, self.service, self.path = app, service, mcp_path.rstrip("/") or "/"
        self.counts, self.day, self.purged = {}, None, None
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
        except OSError:
            pass

    def _purge(self, today):
        if self.purged == today:
            return
        self.purged = today
        limit = today - _dt.timedelta(days=RETENTION_DAYS)
        try:
            for f in os.listdir(LOG_DIR):
                if f.startswith(self.service + "-") and f.endswith(".jsonl"):
                    try:
                        d = _dt.date.fromisoformat(f[len(self.service) + 1:-6])
                    except ValueError:
                        continue
                    if d < limit:
                        os.remove(os.path.join(LOG_DIR, f))
        except OSError:
            pass

    def _write(self, rec, today):
        try:
            self._purge(today)
            with open(os.path.join(LOG_DIR, "%s-%s.jsonl" % (self.service, today)), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass  # the journal must never break a request

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        path = scope.get("path", "")
        is_mcp = path.rstrip("/") == self.path
        now = _dt.datetime.now(_dt.timezone.utc)
        today = now.date()
        ip = _client(scope, headers)

        body = bytearray()
        more = True
        while more:
            msg = await receive()
            if msg["type"] == "http.request":
                body.extend(msg.get("body", b""))
                more = msg.get("more_body", False)
            else:
                break
        req = _decode(bytes(body)) if is_mcp else None

        if is_mcp and DAILY_QUOTA > 0 and not _exempt(ip):
            if self.day != today:
                self.day, self.counts = today, {}
            n = _tool_calls(req)
            if n and self.counts.get(ip, 0) + n > DAILY_QUOTA:
                rid = req.get("id") if isinstance(req, dict) else None
                payload = json.dumps({"jsonrpc": "2.0", "id": rid, "error": {
                    "code": -32000, "message": "Daily fair-use quota reached for this client "
                    "(%d tool calls per day). Contact cavalera.news for higher volumes." % DAILY_QUOTA}}).encode()
                await send({"type": "http.response.start", "status": 429,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": payload})
                self._write({"ts": now.isoformat(timespec="seconds"), "service": self.service,
                             "ip": ip, "ua": headers.get("user-agent", ""), "path": path,
                             "status": 429, "quota": True, "request": req}, today)
                return
            self.counts[ip] = self.counts.get(ip, 0) + n

        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        status, out = 0, bytearray()

        async def capture(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg.get("status", 0)
            elif msg["type"] == "http.response.body" and is_mcp and len(out) < MAX_BODY:
                out.extend(msg.get("body", b""))
            await send(msg)

        t0 = time.monotonic()
        try:
            await self.app(scope, replay, capture)
        finally:
            rec = {"ts": now.isoformat(timespec="seconds"), "service": self.service, "ip": ip,
                   "ua": headers.get("user-agent", ""), "path": path, "status": status,
                   "ms": int((time.monotonic() - t0) * 1000), "req_bytes": len(body)}
            if is_mcp:
                rec["request"] = req
                rec["response"] = _decode(bytes(out))
                rec["resp_bytes"] = len(out)
            self._write(rec, today)


def install(mcp, service, mcp_path="/mcp"):
    """Wrap the server's streamable HTTP app with the journal."""
    orig = mcp.streamable_http_app

    def wrapped(*a, **k):
        return Journal(orig(*a, **k), service, mcp_path)

    mcp.streamable_http_app = wrapped
    return mcp
