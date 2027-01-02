"""@role: 按插件 manifest 能力与 core_hooks.fetch_work_metrics 按需补全单作品互动数据。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..db.sidecars import merge_stats_extra, sanitize_stats_extra
from .context import RequestContext

_sanitize_stats_extra = sanitize_stats_extra

_FAIL_COOLDOWN_SEC = 300.0
_INFLIGHT: dict[tuple[str, str], asyncio.Task[dict[str, Any]]] = {}
_RECENT_FAIL_AT: dict[tuple[str, str], float] = {}


def _extract_current_metrics(detail: dict[str, Any]) -> dict[str, int]:
  out: dict[str, int] = {}
  for col in ("like_count", "bookmark_count", "view_count", "reply_count", "retweet_count"):
    if detail.get(col) is not None:
      try:
        out[col] = max(0, int(detail[col]))
      except (TypeError, ValueError):
        pass
  return out


def _sanitize_metrics_dict(raw: Any) -> dict[str, int]:
  if not isinstance(raw, dict):
    return {}
  out: dict[str, int] = {}
  for col in ("like_count", "bookmark_count", "view_count", "reply_count", "retweet_count"):
    if col in raw and raw[col] is not None:
      try:
        out[col] = max(0, int(raw[col]))
      except (TypeError, ValueError):
        pass
  return out


def _load_plugin_raw_config(plugin: Any) -> dict[str, Any]:
  for attr in ("load_raw_config", "load_config"):
    fn = getattr(plugin, attr, None)
    if callable(fn):
      try:
        cfg = fn()
        return cfg if isinstance(cfg, dict) else {}
      except Exception:
        return {}
  return {}


async def handle_refresh_work_metrics(ctx: RequestContext, work_row_id: int) -> None:
  srv = ctx.server
  try:
    payload = ctx.json_body()
  except Exception:
    payload = {}
  if not isinstance(payload, dict):
    payload = {}
  src_param = str(payload.get("source") or ctx.q_str("source", "")).strip().lower() or None
  force = bool(payload.get("force", False))

  detail = await asyncio.to_thread(srv.db.get_work_detail, work_row_id, source=src_param)
  if detail is None:
    await ctx.send_json({"ok": False, "error": "作品不存在"}, status=404)
    return

  eff_source = str(detail.get("source") or src_param or "").strip().lower()
  work_id_str = str(detail.get("work_id") or "").strip()
  extra_meta = detail.get("extra_metadata") if isinstance(detail.get("extra_metadata"), dict) else {}
  existing_synced_at = int(extra_meta.get("metrics_synced_at") or 0)

  if existing_synced_at > 0 and not force:
    await ctx.send_json({
      "ok": True,
      "skipped": True,
      "metrics": _extract_current_metrics(detail),
      "stats_extra": merge_stats_extra(extra_meta.get("stats_extra"), None),
      "metrics_synced_at": existing_synced_at,
    })
    return

  pm = getattr(srv, "plugin_manager", None)
  plugin = pm.get_plugin(eff_source) if pm is not None and eff_source else None
  manifest = getattr(plugin, "manifest", None) if plugin is not None else None
  if not isinstance(manifest, dict) or not manifest.get("supports_work_metrics_refresh"):
    await ctx.send_json({"ok": True, "skipped": True, "reason": "unsupported"})
    return

  hooks = plugin.get_hooks() if callable(getattr(plugin, "get_hooks", None)) else None
  fetch_fn = hooks.get("fetch_work_metrics") if hooks is not None and callable(getattr(hooks, "get", None)) else None
  if not callable(fetch_fn):
    await ctx.send_json({"ok": True, "skipped": True, "reason": "missing_hook"})
    return

  key = (eff_source, work_id_str)
  now_mono = time.monotonic()
  last_fail = _RECENT_FAIL_AT.get(key)
  if not force and last_fail is not None and (now_mono - last_fail) < _FAIL_COOLDOWN_SEC:
    await ctx.send_json({"ok": False, "skipped": True, "reason": "cooldown"})
    return

  task = _INFLIGHT.get(key)
  created = False
  if task is None or task.done():
    cfg = _load_plugin_raw_config(plugin)

    async def _run_fetch() -> dict[str, Any]:
      res = await fetch_fn(detail, cfg)
      return res if isinstance(res, dict) else {"ok": False, "error": "返回格式无效"}

    task = asyncio.create_task(_run_fetch())
    _INFLIGHT[key] = task
    created = True

  try:
    res = await asyncio.shield(task)
  except Exception as exc:
    _RECENT_FAIL_AT[key] = time.monotonic()
    await ctx.send_json({"ok": False, "error": f"拉取失败 ({type(exc).__name__})"}, status=502)
    return
  finally:
    if created and _INFLIGHT.get(key) is task:
      _INFLIGHT.pop(key, None)

  if not res.get("ok"):
    _RECENT_FAIL_AT[key] = time.monotonic()
    await ctx.send_json({"ok": False, "error": str(res.get("error") or "互动数据不可用")})
    return

  metrics = _sanitize_metrics_dict(res.get("metrics"))
  stats_extra = _sanitize_stats_extra(res.get("stats_extra"))
  _RECENT_FAIL_AT.pop(key, None)
  now_ts = int(time.time())
  patched = await asyncio.to_thread(srv.db.patch_work_metrics, work_row_id, metrics, synced_at=now_ts,
    stats_extra=stats_extra, source=eff_source)
  updated_meta = patched.get("extra_metadata") or {}
  applied_metrics = patched.get("metrics") or metrics
  applied_stats_extra = patched.get("stats_extra") if isinstance(patched.get("stats_extra"), dict) else stats_extra
  srv.broadcast_sync({
    "type": "work_online_updated",
    "data": {
      "id": work_row_id,
      "source": eff_source,
      "work_id": work_id_str,
      "extra_metadata": updated_meta,
      "metrics": applied_metrics,
      "stats_extra": applied_stats_extra,
    },
  })
  await ctx.send_json({
    "ok": True,
    "metrics": applied_metrics,
    "stats_extra": applied_stats_extra,
    "metrics_synced_at": now_ts,
  })
