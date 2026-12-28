"""父进程内部协调路由（仅限本机子进程持随机 Token 调用）。"""

from __future__ import annotations

from .context import RequestContext


async def handle_internal_routes(ctx: RequestContext) -> bool:
    if not ctx.path.startswith("/api/internal/ratelimit/"):
        return False

    coord = ctx.server.ratelimit_coordinator
    token = ctx.headers.get("x-phanes-token", "")
    if not coord.verify_token(token):
        await ctx.send_json({"error": "Forbidden"}, status=403)
        return True

    if ctx.method != "POST":
        await ctx.send_json({"error": "Method Not Allowed"}, status=405)
        return True

    body = ctx.json_body()
    hostname = str(body.get("hostname") or "")

    if ctx.path == "/api/internal/ratelimit/acquire":
        res = coord.acquire(
            hostname,
            delay=float(body.get("delay") or 0.0),
            concurrency=int(body.get("concurrency") or 0),
            lease_ttl=float(body.get("lease_ttl") or 120.0),
        )
        await ctx.send_json(res)
        return True

    if ctx.path == "/api/internal/ratelimit/release":
        res = coord.release(hostname, body.get("lease_id"))
        await ctx.send_json(res)
        return True

    if ctx.path == "/api/internal/ratelimit/backoff":
        res = coord.report_backoff(hostname, float(body.get("seconds") or 0.0))
        await ctx.send_json(res)
        return True

    await ctx.send_json({"error": "Not Found"}, status=404)
    return True
