"""抖音爬虫公共基类、事件发射器与待办取消收藏队列执行器 (plugins/douyin/spider_common.py)。"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Callable

from core.creeper import BaseSpider, Request, Response, logger

try:
  from . import cdp_client, config, tab_listener
  from .api_client import DouyinAuthError, DouyinVerificationRequiredError
  from .chrome import chrome
  from .media_pipeline import handle_download_error, resolve_original_play_response, save_media_response
  from .tab_controller import DouyinTab
except ImportError:
  import cdp_client
  import config
  import tab_listener
  from api_client import DouyinAuthError, DouyinVerificationRequiredError
  from chrome import chrome
  from media_pipeline import handle_download_error, resolve_original_play_response, save_media_response
  from tab_controller import DouyinTab

_EVENT_EMITTER: Callable[[str, dict[str, Any]], None] | None = None

# 翻页队列背压迟滞阈值：待下载请求超过高水位暂停翻页，消费至低于低水位再恢复
BACKPRESSURE_HIGH_WATER = 40
BACKPRESSURE_LOW_WATER = 20
BACKPRESSURE_POLL_INTERVAL = 0.5

def set_event_emitter(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
  global _EVENT_EMITTER
  _EVENT_EMITTER = fn
  cdp_client.set_event_emitter(fn)
  tab_listener.set_event_emitter(fn)

def emit(event_type: str, data: dict[str, Any]) -> None:
  if _EVENT_EMITTER is not None:
    try:
      _EVENT_EMITTER(event_type, data)
    except Exception:
      pass

async def flush_pending_unfavorites(tab: DouyinTab, *, uid: str = "", queue_path: str = config.PENDING_UNFAVORITE_PATH,
  delay_sec: float = 1.0, uncollect_fn: Callable[..., Any] | None = None) -> set[str]:
  """
    在拉取收藏夹列表之前逐条执行 pending_unfavorite.json 待办队列：
    - 每条间隔 ~1s 防风控；
    - 成功一条原子写回移除一条；
    - 暂未成功项保留在队列中并返回其 aweme_id 集合，本次爬取同步跳过防重爬。
    """
  pending = config.load_pending_unfavorites(queue_path)
  if not pending:
    return set()

  executor = uncollect_fn or chrome.uncollect_aweme
  logger.info("DouyinUnfav", "start", f"检测到 {len(pending)} 条待办取消在线收藏记录，开始优先同步...")
  remaining = list(pending)
  failed_ids: set[str] = set()
  succeeded = 0

  for idx, item in enumerate(pending):
    aid = item["aweme_id"]
    atype = int(item.get("aweme_type") or 0)
    try:
      ok, sc, msg = await executor(tab, aid, aweme_type=atype, uid=uid)
    except Exception as ex:
      ok, sc, msg = False, -1, str(ex)

    if ok:
      succeeded += 1
      remaining = [it for it in remaining if it["aweme_id"] != aid]
      config.save_pending_unfavorites(remaining, queue_path)
      logger.info("DouyinUnfav", "save", f"已同步取消在线收藏: {aid} (剩余 {len(remaining)} 条)")
    else:
      failed_ids.add(aid)
      logger.warning("DouyinUnfav", "warn", f"取消在线收藏暂未成功 ({aid}, code={sc}, {msg})，本次爬取将跳过该作品")

    if idx < len(pending) - 1 and delay_sec > 0:
      await asyncio.sleep(random.uniform(delay_sec * 0.85, delay_sec * 1.25))

  logger.info("DouyinUnfav", "finish", f"待办取消收藏处理完毕: 成功 {succeeded} 条，暂留 {len(failed_ids)} 条")
  return failed_ids

async def flush_pending_moves(tab: DouyinTab, *, queue_path: str = config.PENDING_MOVE_FAVORITE_PATH,
  delay_sec: float = 1.0, move_fn: Callable[..., Any] | None = None) -> int:
  """在拉取收藏夹列表之前逐条执行 pending_move_favorite.json 待办队列。"""
  pending = config.load_pending_moves(queue_path)
  if not pending:
    return 0

  executor = move_fn or chrome.move_aweme_to_collect
  logger.info("DouyinMove", "start", f"检测到 {len(pending)} 条待办移动收藏夹记录，开始优先同步...")
  remaining = list(pending)
  succeeded = 0

  for idx, item in enumerate(pending):
    aid = item["aweme_id"]
    to_cid = item["to_collects_id"]
    to_name = item.get("to_collects_name") or to_cid
    from_cid = item.get("from_collects_id") or ""
    try:
      ok, sc, msg = await executor(tab, aid, to_collects_id=to_cid, to_collects_name=to_name, from_collects_id=from_cid)
    except Exception as ex:
      ok, sc, msg = False, -1, str(ex)

    if ok:
      succeeded += 1
      remaining = [it for it in remaining if it["aweme_id"] != aid]
      config.save_pending_moves(remaining, queue_path)
      logger.info("DouyinMove", "move", f"已同步移动至「{to_name}」: {aid} (剩余 {len(remaining)} 条)")
    else:
      logger.warning("DouyinMove", "warn", f"移动收藏夹暂未成功 ({aid} -> {to_name}, code={sc}, {msg})，保留待办")

    if idx < len(pending) - 1 and delay_sec > 0:
      await asyncio.sleep(random.uniform(delay_sec * 0.85, delay_sec * 1.25))

  logger.info("DouyinMove", "finish", f"待办移动收藏夹处理完毕: 成功 {succeeded} 条，暂留 {len(remaining)} 条")
  return succeeded

async def flush_local_favorite_unfavorites(
  candidates: dict[str, int],
  *,
  uid: str = "",
  queue_path: str = config.PENDING_UNFAVORITE_PATH,
  delay_sec: float = 1.0,
  uncollect_fn: Callable[..., Any] | None = None,
  stop_event: asyncio.Event | None = None,
) -> tuple[int, int]:
  """在本地收藏夹全部下载完成后批量取消在线收藏；失败或风控时写入既有待办队列供下次重试。"""
  items: list[tuple[str, int]] = []
  seen: set[str] = set()
  for raw_id, raw_type in (candidates or {}).items():
    aid = str(raw_id or "").strip()
    if not aid or aid in seen:
      continue
    seen.add(aid)
    items.append((aid, int(raw_type or 0)))
  if not items or (stop_event is not None and stop_event.is_set()):
    return 0, 0

  executor = uncollect_fn or chrome.uncollect_via_active_cdp
  logger.info("DouyinLocalFav", "start", f"本地收藏夹下载完成，开始自动取消 {len(items)} 条作品的网站收藏...")
  succeeded = 0
  queued = 0
  for idx, (aid, atype) in enumerate(items):
    if stop_event is not None and stop_event.is_set():
      break
    try:
      ok, sc, msg = await executor(aid, aweme_type=atype, uid=uid)
    except (DouyinAuthError, DouyinVerificationRequiredError) as ex:
      rest = items[idx:]
      for rem_id, rem_type in rest:
        config.enqueue_pending_unfavorite(rem_id, aweme_type=rem_type, path=queue_path)
      queued += len(rest)
      logger.warning("DouyinLocalFav", "auth", f"自动取消收藏遇登录/验证异常，剩余 {len(rest)} 条已写入待办队列: {ex}")
      break
    except asyncio.CancelledError:
      raise
    except Exception as ex:
      ok, sc, msg = False, -1, str(ex)

    if ok:
      succeeded += 1
      logger.info("DouyinLocalFav", "save", f"已自动取消网站收藏: {aid}")
    else:
      config.enqueue_pending_unfavorite(aid, aweme_type=atype, path=queue_path)
      queued += 1
      logger.warning("DouyinLocalFav", "warn", f"自动取消收藏失败 ({aid}, code={sc}, {msg})，已写入待办队列待下次重试")

    if idx < len(items) - 1 and delay_sec > 0:
      await asyncio.sleep(random.uniform(delay_sec * 0.85, delay_sec * 1.25))

  logger.info("DouyinLocalFav", "finish", f"本地收藏夹自动取消收藏完成: 成功 {succeeded} 条，入队待重试 {queued} 条")
  return succeeded, queued

class _BaseDouyinSpider(BaseSpider):
  def __init__(self, target_label: str, *, max_pages: int | None = None) -> None:
    super().__init__()
    self.target_label = target_label
    self.max_pages = max_pages
    self.name = target_label
    self._tab: DouyinTab | None = None
    self._queued: set[str] = set()
    self._pending_works: dict[tuple[str, str], Any] = {}
    self._start_time: float = 0.0
    self.current_page_num: int = 0
    self.active_label: str = target_label
    self.stats: dict[str, int] = {"tweets": 0, "tags": 0, "queued": 0, "downloaded": 0, "copied": 0, "skipped": 0,
      "failed": 0, "bytes": 0, "stubbed_images": 0}

  async def resolve_original_play(self, request: Request, response: Response) -> None:
    await resolve_original_play_response(self, request, response)

  async def save_media(self, request: Request, response: Response) -> None:
    await save_media_response(self, request, response, emit)

  async def on_download_error(self, request: Request, exc: Exception) -> None:
    await handle_download_error(self, request, exc)

  def pending_download_count(self) -> int:
    return max(len(self), BaseSpider.len())

  async def wait_queue_backpressure(self, *, high_water: int = BACKPRESSURE_HIGH_WATER,
    low_water: int = BACKPRESSURE_LOW_WATER, poll_interval: float = BACKPRESSURE_POLL_INTERVAL) -> bool:
    """待下载队列超过高水位时暂停翻页，待消费至低水位以下再恢复。返回是否触发过背压等待。"""
    pending = self.pending_download_count()
    if pending <= high_water:
      return False

    started = time.monotonic()
    logger.info(self.name, "backpressure", f"待下载队列已达 {pending} 条 (> {high_water})，暂停翻页等待消费至 < {low_water} 条...")
    while True:
      await asyncio.sleep(poll_interval)
      pending = self.pending_download_count()
      if pending < low_water:
        waited = time.monotonic() - started
        logger.info(self.name, "backpressure", f"待下载队列降至 {pending} 条 (< {low_water})，暂停 {waited:.1f}s 后继续翻页")
        return True

  def _sync_blocked_count(self) -> None:
    if self._tab is not None:
      self.stats["stubbed_images"] = max(self.stats["stubbed_images"], self._tab.blocked_media_count)

  async def close(self) -> None:
    self._sync_blocked_count()
    elapsed = (time.monotonic() - self._start_time) if self._start_time > 0 else 0.0
    mb = self.stats["bytes"] / (1024 * 1024)
    logger.info(self.name, "close",
      (f"完成 ({elapsed:.1f}s) | 作品: {self.stats['tweets']}, " f"下载: {self.stats['downloaded']}, 复用: {self.stats['copied']}, " f"跳过: {self.stats['skipped']}, 失败: {self.stats['failed']}, 流量: {mb:.2f} MB"))
