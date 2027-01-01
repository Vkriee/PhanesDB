"""Twitter / X twifork 接口模式时间线分页抓取与入库协作器。"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Awaitable, Callable

import httpx

from core.creeper import logger

try:
  from ..graphql_parser import _parsePocketDetail, _parse_user_profile_dict
  from ..library_index import sanitize_folder_name
  from ..media_pipeline import _filter_like_media, process_likes_batch
except ImportError:
  from graphql_parser import _parsePocketDetail, _parse_user_profile_dict
  from library_index import sanitize_folder_name
  from media_pipeline import _filter_like_media, process_likes_batch

from .errors import (
  AUTH_FATAL_ERRORS,
  Forbidden,
  RequestTimeout,
  ServerError,
  TooManyRequests,
  TwiforkVerificationRequiredError,
  UserNotFound,
  UserUnavailable,
  compute_rate_limit_wait_sec,
)

_MAX_RL_RETRIES = 3
_MAX_TRANSIENT_ERRORS = 6
_TRANSIENT_ERRORS = (ServerError, RequestTimeout, httpx.TimeoutException, httpx.TransportError)


async def _sleep_interruptible(seconds: float, stop_event: asyncio.Event | None) -> bool:
  delay = max(0.0, float(seconds))
  if delay <= 0:
    return bool(stop_event is not None and stop_event.is_set())
  if stop_event is None:
    await asyncio.sleep(delay)
    return False
  if stop_event.is_set():
    return True
  try:
    await asyncio.wait_for(stop_event.wait(), timeout=delay)
    return True
  except asyncio.TimeoutError:
    return False


def _compute_rl_wait_seconds(
  headers: dict[str, str] | None,
  *,
  api: Any,
  op_name: str,
  rl_attempt: int,
  max_rl_wait: float,
) -> float:
  """优先依据响应头或配额桶重置时间计算等待秒数；缺失重置时间时使用递增退避。"""
  norm_headers = headers or {}
  header_wait = compute_rate_limit_wait_sec(norm_headers, default_sec=0.0)
  if header_wait > 0:
    return min(max_rl_wait, max(5.0, header_wait))

  tracker = getattr(api, "quota_tracker", None)
  buckets = getattr(tracker, "buckets", None)
  if isinstance(buckets, dict):
    bucket = buckets.get(op_name)
    if isinstance(bucket, dict):
      reset_ts = float(bucket.get("reset") or 0.0)
      now = time.time()
      if reset_ts > now:
        return min(max_rl_wait, max(5.0, reset_ts - now + 3.0))

  base_backoff = 60.0 * (2 ** max(0, int(rl_attempt) - 1))
  return min(max_rl_wait, max(5.0, base_backoff * random.uniform(0.95, 1.05)))


async def _call_init_with_retry(
  spider: Any,
  api: Any,
  *,
  label: str,
  op_name: str,
  fn: Callable[[], Awaitable[Any]],
  max_rl_wait: float,
  stop_event: asyncio.Event | None,
) -> Any:
  """为初始化阶段的账号/画师资料查询提供 429 等待重试与临时 5xx/网络退避保护。"""
  rl_attempts = 0
  transient_errors = 0
  while True:
    if stop_event is not None and stop_event.is_set():
      raise asyncio.CancelledError("收到停止指令")
    try:
      return await fn()
    except TooManyRequests as rl_ex:
      if rl_attempts >= _MAX_RL_RETRIES:
        raise
      rl_attempts += 1
      wait_s = _compute_rl_wait_seconds(
        rl_ex.headers, api=api, op_name=op_name, rl_attempt=rl_attempts, max_rl_wait=max_rl_wait
      )
      logger.warning(
        spider.name, "rate_limit", f"{label} 触发限流，等待 {wait_s:.0f}s 后重试 ({rl_attempts}/{_MAX_RL_RETRIES})..."
      )
      if await _sleep_interruptible(wait_s, stop_event):
        raise asyncio.CancelledError("收到停止指令")
    except _TRANSIENT_ERRORS as tr_ex:
      transient_errors += 1
      if transient_errors >= _MAX_TRANSIENT_ERRORS:
        raise
      backoff = min(2.0 * transient_errors, 10.0)
      logger.warning(
        spider.name,
        "init",
        f"{label} 遭遇临时异常 ({tr_ex.__class__.__name__})，{backoff:.0f}s 后重试 ({transient_errors}/{_MAX_TRANSIENT_ERRORS})...",
      )
      if await _sleep_interruptible(backoff, stop_event):
        raise asyncio.CancelledError("收到停止指令")


async def _paginate_timeline(spider: Any, user_id: str, emit_fn: Callable[[str, dict[str, Any]], None], *,
  config_mod: Any) -> None:
  api = spider._api_client
  is_likes = bool(getattr(spider, "is_likes_spider", False))
  op_name = "Likes" if is_likes else "UserMedia"
  fetcher = api.get_user_likes_page if is_likes else api.get_user_media_page
  stop_event = getattr(api, "stop_event", None)
  media_filter = str(getattr(spider, "media_filter", "all") or "all").strip().lower()

  cursor: str | None = None
  seen_cursors: set[str] = set()
  seen_tweet_ids: set[str] = set()
  consecutive_empty = 0
  consecutive_errors = 0
  no_new_batches = 0
  rl_attempts = 0
  pages_received = 0
  stop_batches = max(1, int(getattr(config_mod, "update_stop_batches", 1)))
  base_scroll_delay = float(getattr(config_mod, "scroll_delay", 1.6))
  max_rl_wait = float(getattr(config_mod, "max_rate_limit_wait", 900.0))
  human_rest_every = max(0, int(getattr(config_mod, "human_rest_every_pages", 10)))
  human_rest_min = max(0.0, float(getattr(config_mod, "human_rest_min", 5.0)))
  human_rest_max = max(human_rest_min, float(getattr(config_mod, "human_rest_max", 9.5)))
  next_human_rest_page = (
    max(4, human_rest_every + random.randint(-2, 3)) if (human_rest_every > 0 and human_rest_max > 0) else 0
  )

  logger.info(spider.name, "getMedias", f"开始通过 twifork 接口模式抓取 {op_name} (uid={user_id})")
  while True:
    if stop_event is not None and stop_event.is_set():
      return
    if spider.max_pages is not None and spider.current_page_num >= spider.max_pages:
      return
    try:
      payload, headers = await fetcher(user_id, cursor=cursor, count=20)
    except TooManyRequests as rl_ex:
      if rl_attempts >= _MAX_RL_RETRIES:
        logger.error(spider.name, "rate_limit", f"{op_name} 连续触发 HTTP 429，终止当前目标")
        return
      rl_attempts += 1
      wait_s = _compute_rl_wait_seconds(
        rl_ex.headers, api=api, op_name=op_name, rl_attempt=rl_attempts, max_rl_wait=max_rl_wait
      )
      logger.warning(
        spider.name, "rate_limit", f"{op_name} 触发 HTTP 429，等待 {wait_s:.0f}s 后重试 ({rl_attempts}/{_MAX_RL_RETRIES})..."
      )
      if await _sleep_interruptible(wait_s, stop_event):
        return
      continue
    except _TRANSIENT_ERRORS as tr_ex:
      consecutive_errors += 1
      logger.warning(
        spider.name,
        "getMedias",
        f"{op_name} 接口临时异常 ({tr_ex.__class__.__name__})，第 {consecutive_errors}/{_MAX_TRANSIENT_ERRORS} 次，准备自动重试...",
      )
      if consecutive_errors >= _MAX_TRANSIENT_ERRORS:
        logger.error(spider.name, "getMedias", f"连续 {consecutive_errors} 次接口异常，中止抓取（共解析 {pages_received} 页）")
        return
      if await _sleep_interruptible(min(2.0 * consecutive_errors, 10.0), stop_event):
        return
      continue

    parsed = _parsePocketDetail(payload)
    if parsed.user_unavailable:
      logger.warning(spider.name, "getMedias", f"目标用户 {spider.xid} 不可用，跳过抓取")
      return
    if parsed.rate_limited and not parsed.has_timeline:
      api.quota_tracker.record_rate_limit(f"https://x.com/i/api/graphql/x/{op_name}", headers, 429)
      if rl_attempts >= _MAX_RL_RETRIES:
        logger.warning(spider.name, "rate_limit", f"{op_name} 连续返回 GraphQL 限流错误 (code 88)，结束翻页")
        return
      rl_attempts += 1
      wait_s = _compute_rl_wait_seconds(
        headers, api=api, op_name=op_name, rl_attempt=rl_attempts, max_rl_wait=max_rl_wait
      )
      logger.warning(
        spider.name,
        "rate_limit",
        f"{op_name} 返回 GraphQL 限流 (code 88)，等待 {wait_s:.0f}s 后重试 ({rl_attempts}/{_MAX_RL_RETRIES})...",
      )
      if await _sleep_interruptible(wait_s, stop_event):
        return
      continue

    if not parsed.has_timeline:
      consecutive_errors += 1
      err_info = "; ".join(parsed.graphql_errors[:2]) if parsed.graphql_errors else "响应体缺失有效时间线"
      logger.warning(
        spider.name,
        "getMedias",
        f"{op_name} 收到异常响应 ({err_info})，第 {consecutive_errors}/{_MAX_TRANSIENT_ERRORS} 次，尝试恢复...",
      )
      if consecutive_errors >= _MAX_TRANSIENT_ERRORS:
        logger.error(spider.name, "getMedias", f"连续 {consecutive_errors} 次收到异常响应，中止抓取（共解析 {pages_received} 页）")
        return
      if await _sleep_interruptible(min(2.0 * consecutive_errors, 10.0), stop_event):
        return
      continue

    rl_attempts = 0
    consecutive_errors = 0
    pages_received += 1
    spider.current_page_num = pages_received

    # 跨页去重 + 提前按目标媒体筛选裁剪，保证推文计数与入库统计与浏览器模式对齐
    fresh_likes = []
    for media in parsed.medias:
      if media.entryId in seen_tweet_ids:
        continue
      seen_tweet_ids.add(media.entryId)
      imgs, _, vids, _ = _filter_like_media(media, media_filter)
      if imgs or vids:
        fresh_likes.append(media)

    if fresh_likes:
      spider.stats["tweets"] += len(fresh_likes)
      media_in_batch, new_queued, copied_cnt = await process_likes_batch(spider, fresh_likes, emit_fn)
      logger.info(
        spider.name,
        "getMedias",
        f"解析 {len(fresh_likes)} 条推文 ({media_in_batch} 个媒体): 新下载 {new_queued}, 本地复用 {copied_cnt}",
      )
      if config_mod.load_json_method == config_mod.UPDATE:
        if new_queued == 0 and copied_cnt == 0 and media_in_batch > 0:
          no_new_batches += 1
          if no_new_batches >= stop_batches or media_in_batch >= 10:
            logger.info(spider.name, "getMedias", "增量模式：当前页面媒体已全部在库中（已完成元数据回填），停止翻页")
            return
        else:
          no_new_batches = 0

    if parsed.terminated:
      return
    next_cursor = parsed.bottom_cursor
    cursor_is_new = bool(next_cursor and next_cursor != cursor and next_cursor not in seen_cursors)

    # 与浏览器模式对齐：仅当 raw_entry_count == 0 才视为空页（纯文字推文不误判为空页）
    if parsed.raw_entry_count == 0:
      consecutive_empty += 1
      if not cursor_is_new:
        logger.info(spider.name, "getMedias", f"收到空时间线页且无推进游标，确认已到达底部（共解析 {pages_received} 页）")
        return
      if consecutive_empty >= 5:
        logger.info(spider.name, "getMedias", f"连续 {consecutive_empty} 页无可见推文，停止翻页（共解析 {pages_received} 页）")
        return
    else:
      consecutive_empty = 0

    if not cursor_is_new:
      return
    if spider.max_pages is not None and spider.current_page_num >= spider.max_pages:
      return

    seen_cursors.add(next_cursor)
    cursor = next_cursor

    factor, wait_reset_sec, log_msg = api.quota_tracker.compute_page_pace(
      headers, base_scroll_delay, max_rl_wait=max_rl_wait
    )
    if log_msg:
      logger.warning(spider.name, "rate_limit", log_msg)
    if wait_reset_sec > 0:
      if await _sleep_interruptible(wait_reset_sec, stop_event):
        return
    elif base_scroll_delay >= 0.2:
      pause = random.uniform(0.85, 1.25) * base_scroll_delay * factor
      if await _sleep_interruptible(pause, stop_event):
        return

    # 对齐浏览器模式：周期性翻页拟人微停顿（后台下载不受影响继续运行）
    if next_human_rest_page > 0 and pages_received >= next_human_rest_page:
      rest_sec = random.uniform(human_rest_min, human_rest_max)
      logger.info(
        spider.name,
        "pacing",
        f"拟人防风控停顿: 已翻 {pages_received} 页，随机休息 {rest_sec:.1f}s（后台图片下载继续进行）...",
      )
      if await _sleep_interruptible(rest_sec, stop_event):
        return
      next_human_rest_page = pages_received + max(4, human_rest_every + random.randint(-2, 3))


async def run_twifork_crawl(spider: Any, emit_fn: Callable[[str, dict[str, Any]], None], *,
  config_mod: Any) -> None:
  """执行单个 TwitterSpider 的 twifork 接口模式初始化与分页抓取。"""
  api = spider._api_client
  if isinstance(getattr(api, "_auth_fatal", None), BaseException):
    spider._active = False
    return

  stop_event = getattr(api, "stop_event", None)
  is_likes = bool(getattr(spider, "is_likes_spider", False))
  max_rl_wait = float(getattr(config_mod, "max_rate_limit_wait", 900.0))
  pacer_entered = False
  try:
    await api.switch_pacer.wait_before_next_artist(
      switch_delay=float(getattr(config_mod, "tab_switch_delay", 15.0)),
      artist_rest_every=int(getattr(config_mod, "artist_rest_every", 8)),
      artist_rest_min=float(getattr(config_mod, "artist_rest_min", 15.0)),
      artist_rest_max=float(getattr(config_mod, "artist_rest_max", 26.0)),
      max_rl_wait=max_rl_wait,
      log_fn=lambda msg: logger.info(spider.name, "pacing", msg),
    )
    pacer_entered = True
    if stop_event is not None and stop_event.is_set():
      return

    profile_data: dict[str, Any] | None = None
    user_id = str(getattr(spider, "_user_id", "") or "").strip()

    if is_likes and (not spider.xid or not user_id):
      self_uid, self_name = await _call_init_with_retry(
        spider,
        api,
        label="解析当前账号",
        op_name="v11:account/settings",
        fn=api.resolve_self_account,
        max_rl_wait=max_rl_wait,
        stop_event=stop_event,
      )
      if self_uid and not user_id:
        user_id = self_uid
      if self_name and not spider.xid:
        spider.xid = self_name
        if hasattr(config_mod, "persist_account_name"):
          config_mod.persist_account_name(self_name)

    if spider.xid:
      user_res = await _call_init_with_retry(
        spider,
        api,
        label="UserByScreenName",
        op_name="UserByScreenName",
        fn=lambda: api.get_user_by_screen_name(spider.xid),
        max_rl_wait=max_rl_wait,
        stop_event=stop_event,
      )
      profile_data = _parse_user_profile_dict(user_res)
      resolved_uid = str((user_res or {}).get("rest_id") or (profile_data or {}).get("external_id") or "").strip()
      if resolved_uid:
        user_id = resolved_uid
    elif user_id:
      user_res = await _call_init_with_retry(
        spider,
        api,
        label="UserByRestId",
        op_name="UserByRestId",
        fn=lambda: api.get_user_by_rest_id(user_id),
        max_rl_wait=max_rl_wait,
        stop_event=stop_event,
      )
      profile_data = _parse_user_profile_dict(user_res)

    if not user_id:
      raise RuntimeError(f"未能解析用户 {spider.xid or 'Likes'} 的数字 ID")

    if profile_data:
      if not spider.xid and profile_data.get("handle"):
        spider.xid = str(profile_data["handle"]).strip()
      spider.username = sanitize_folder_name(
        str(profile_data.get("display_name") or spider.xid or user_id), fallback=spider.xid or user_id
      )
    else:
      spider.username = sanitize_folder_name(spider.xid or user_id, fallback="Likes")
    if not spider.xid:
      spider.xid = user_id
    spider.name = f"{spider.username}({spider.xid})"
    logger.info(spider.name, "init", f"twifork 接口模式就绪 (uid={user_id}, 显示名={spider.username})")
    spider._prepare_creator_dir(profile_data)
    await _paginate_timeline(spider, user_id, emit_fn, config_mod=config_mod)
  except AUTH_FATAL_ERRORS as ex:
    api._auth_fatal = ex
    emit_fn("auth_error", {"kind": "cookies", "reason": "auth_failed", "message": str(ex)})
    raise
  except Forbidden as ex:
    msg = f"Twitter 接口返回 HTTP 403（可能需要重新登录或账号受限）: {ex}"
    emit_fn("auth_error", {"kind": "cookies", "reason": "http_403", "message": msg})
    logger.warning(spider.name, "init", msg)
  except TooManyRequests as ex:
    logger.error(spider.name, "rate_limit", f"初始化阶段连续触发限流，跳过当前目标: {ex}")
  except _TRANSIENT_ERRORS as ex:
    logger.error(spider.name, "init", f"初始化阶段连续遇到临时异常，跳过当前目标: {ex}")
  except (UserUnavailable, UserNotFound) as ex:
    logger.warning(spider.name, "init", f"跳过不可用目标: {ex}")
  except TwiforkVerificationRequiredError as ex:
    logger.error(spider.name, "verify", str(ex))
  except asyncio.CancelledError:
    raise
  finally:
    spider._active = False
    if pacer_entered:
      api.switch_pacer.mark_artist_finished()


__all__ = ["run_twifork_crawl"]
