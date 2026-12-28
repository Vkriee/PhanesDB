"""抖音混合在线取消收藏与移动收藏夹协议动作 (plugins/douyin/online_actions.py)。

职责：
- 待办取消收藏队列 (`pending_unfavorite.json`) 与待办移动收藏夹队列 (`pending_move_favorite.json`) 原子读写；
- 运行中复用活跃爬虫子进程 RPC，未运行时零打扰 Chrome 9222 直接原子入队；
- 合并已知收藏夹与本地库收藏夹提供目标收藏夹列表 (`list_favorite_folders`)。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode
import uuid

from core.app_config import PROJECT_ROOT
from core.cdp_hub import get_active_cdp_hub
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext
from core.plugin_sdk import resolve_plugin_proxy_settings, sanitize_filename

from .api_client import (
    DouyinApiClient,
    DouyinAuthError,
    DouyinVerificationRequiredError,
    inspect_douyin_cookies,
)
from .collects_sync import _DouyinCollectsCDPSession

DEFAULT_DOUYIN_PENDING_QUEUE_PATH = os.path.join(
    PROJECT_ROOT, "plugins", "douyin", "data", "pending_unfavorite.json"
)
DEFAULT_DOUYIN_PENDING_MOVE_PATH = os.path.join(
    PROJECT_ROOT, "plugins", "douyin", "data", "pending_move_favorite.json"
)


def _atomic_write_json(path: str, payload: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def load_douyin_pending_unfavorites(
    path: str = DEFAULT_DOUYIN_PENDING_QUEUE_PATH,
) -> list[dict[str, Any]]:
    """读取待办取消在线收藏队列（与 plugins/douyin/config.py 格式完全一致）。"""
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []
    items = raw if isinstance(raw, list) else (raw.get("items") if isinstance(raw, dict) else [])
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        aid = str(it.get("aweme_id") or "").strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        out.append(
            {
                "aweme_id": aid,
                "aweme_type": int(it.get("aweme_type") or 0),
                "created_at": int(it.get("created_at") or 0),
            }
        )
    return out


def enqueue_douyin_pending_unfavorite(
    aweme_id: str,
    aweme_type: int = 0,
    path: str = DEFAULT_DOUYIN_PENDING_QUEUE_PATH,
) -> list[dict[str, Any]]:
    """向待办队列原子追加一条去重记录（.tmp -> os.replace）。"""
    aid = str(aweme_id or "").strip()
    items = load_douyin_pending_unfavorites(path)
    if not aid:
        return items
    if not any(it["aweme_id"] == aid for it in items):
        items.append(
            {
                "aweme_id": aid,
                "aweme_type": int(aweme_type or 0),
                "created_at": int(time.time()),
            }
        )
        _atomic_write_json(path, items)
    return items


def _resolve_douyin_browser_opts(config: dict[str, Any] | None) -> tuple[str, str, str]:
    if not isinstance(config, dict):
        return "127.0.0.1:9222", "", ""
    browser = config.get("browser") if isinstance(config.get("browser"), dict) else {}
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    addr = str(browser.get("chrome_debug_addr") or "127.0.0.1:9222").strip() or "127.0.0.1:9222"
    user_dir = str(paths.get("chrome_user_path") or "").strip()
    profile = str(browser.get("chrome_profile") or "").strip()
    return addr, user_dir, profile


def _parse_douyin_online_post_result(
    status: int,
    body: dict[str, Any] | None,
    err: str,
) -> tuple[bool, int, str]:
    if status == 200 and isinstance(body, dict) and int(body.get("status_code", -1)) == 0:
        return True, 0, ""
    if status == 429:
        return False, 429, str((body or {}).get("status_msg") or err or "HTTP 429")
    sc = int(body.get("status_code", -1)) if isinstance(body, dict) else -1
    msg = (
        str(body.get("status_msg") or err or f"HTTP {status}")
        if isinstance(body, dict)
        else (err or f"HTTP {status}")
    )
    return False, sc, msg


async def _post_douyin_via_connected_hub(
    path: str,
    *,
    form_data: dict[str, Any] | None = None,
    chrome_debug_addr: str = "127.0.0.1:9222",
    chrome_user_path: str = "",
    chrome_profile: str = "",
    timeout: float = 20.0,
    batch_stack: Any | None = None,
    batch_state: dict[str, Any] | None = None,
) -> tuple[bool, int, str]:
    if batch_stack is not None and isinstance(batch_state, dict):
        session_key = ("douyin_cdp_session", chrome_debug_addr, chrome_user_path, chrome_profile)
        entry = batch_state.get(session_key)
        if entry is None:
            sess = _DouyinCollectsCDPSession(
                chrome_debug_addr=chrome_debug_addr,
                chrome_user_path=chrome_user_path,
                chrome_profile=chrome_profile,
                timeout=timeout,
                require_connected_hub=True,
                client_label="online_action:douyin",
            )
            await sess.__aenter__()
            closed = False

            async def _close_sess(*exc_info: Any) -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                await sess.__aexit__(*exc_info)

            try:
                await sess.connect()
            except BaseException:
                await _close_sess(None, None, None)
                raise
            batch_stack.push_async_exit(_close_sess)
            entry = (sess, _close_sess)
            batch_state[session_key] = entry
        else:
            sess, _close_sess = entry

        try:
            status, body, err = await sess.xhr_post_json(path, form_data=form_data)
        except BaseException:
            batch_state.pop(session_key, None)
            try:
                await _close_sess(None, None, None)
            except Exception:
                pass
            raise
        if status == 0:
            batch_state.pop(session_key, None)
            try:
                await _close_sess(None, None, None)
            except Exception:
                pass
        return _parse_douyin_online_post_result(status, body, err)

    async with _DouyinCollectsCDPSession(
        chrome_debug_addr=chrome_debug_addr,
        chrome_user_path=chrome_user_path,
        chrome_profile=chrome_profile,
        timeout=timeout,
        require_connected_hub=True,
        client_label="online_action:douyin",
    ) as sess:
        await sess.connect()
        status, body, err = await sess.xhr_post_json(path, form_data=form_data)
        return _parse_douyin_online_post_result(status, body, err)


async def unfavorite_douyin_work(
    work_id: str,
    *,
    aweme_type: int = 0,
    uid: str = "",
    pending_queue_path: str = DEFAULT_DOUYIN_PENDING_QUEUE_PATH,
    cdp_executor: Callable[..., Awaitable[tuple[bool, int, str]]] | None = None,
    instant_channel: str = "crawler",
) -> dict[str, Any]:
    """
    取消单条抖音作品在线收藏：
    - 传入运行中抖音爬虫或已连接 CDP Hub 的 `cdp_executor` 且执行成功：即时完成；
    - 遇 429 频率限制：抛 `OnlineActionError` 中止批量操作；
    - 未连接浏览器（`cdp_executor is None`）或即时执行未成功：
      不主动探测/建连 Chrome 9222，直接原子入队 pending_unfavorite.json，不阻断本地清理。
    """
    aid = str(work_id or "").strip()
    if not aid.isdigit():
        raise OnlineActionError(f"无效的抖音作品 ID: {aid}")

    ok = False
    has_channel = cdp_executor is not None
    fallback_msg = ""
    if cdp_executor is not None:
        try:
            ok, sc, reason = await cdp_executor(aid, aweme_type=int(aweme_type or 0), uid=uid)
            if not ok and (sc == 429 or "429" in str(reason)):
                raise OnlineActionError("抖音触发频率限制 (429)，已中止批量取消收藏")
        except OnlineActionError:
            raise
        except DouyinVerificationRequiredError:
            ok = False
            fallback_msg = "抖音接口触发人机验证，已加入取消收藏待办，请在完成验证后重新抓取同步"
        except DouyinAuthError:
            ok = False
            fallback_msg = "抖音登录态已失效，已加入取消收藏待办，请重新同步 Cookie 后再抓取"
        except Exception:
            ok = False

    if ok:
        if instant_channel == "hub":
            ok_msg = "已通过已连接的浏览器即时取消在线收藏"
        elif instant_channel == "api":
            ok_msg = "已通过抖音接口模式即时取消在线收藏"
        else:
            ok_msg = "已通过运行中的抖音爬虫即时取消在线收藏"
        return {
            "ok": True,
            "source": "douyin",
            "work_id": aid,
            "mode": "instant",
            "queued": False,
            "results": {"collect": "removed"},
            "message": ok_msg,
        }

    queued_items = await asyncio.to_thread(
        enqueue_douyin_pending_unfavorite,
        aid,
        int(aweme_type or 0),
        pending_queue_path,
    )
    msg = fallback_msg or (
        "即时取消未完成，已加入取消收藏待办，将在下次抖音爬取时自动同步"
        if has_channel
        else "当前未连接调试浏览器，已加入取消收藏待办，将在下次抖音爬取时自动同步"
    )
    return {
        "ok": True,
        "source": "douyin",
        "work_id": aid,
        "mode": "queued",
        "queued": True,
        "pending_count": len(queued_items),
        "results": {"collect": "queued"},
        "message": msg,
    }


async def unfavorite_work(
    work_detail: dict[str, Any],
    config: dict[str, Any],
    ctx: UnfavoriteContext,
) -> dict[str, Any]:
    work_id = str(work_detail.get("work_id") or "").strip()
    extra_meta = work_detail.get("extra_metadata") or {}
    aweme_type = int(extra_meta.get("aweme_type") or 0) if isinstance(extra_meta, dict) else 0
    dy_uid = str((config.get("auth") or {}).get("uid") or "").strip() if isinstance(config, dict) else ""
    queue_path = (
        str(Path(ctx.plugin_dir) / "data" / "pending_unfavorite.json")
        if ctx.plugin_dir
        else DEFAULT_DOUYIN_PENDING_QUEUE_PATH
    )

    cdp_executor: Callable[..., Awaitable[tuple[bool, int, str]]] | None = None
    instant_channel = "crawler"
    if ctx.has_running_instance and ctx.has_running_instance() and ctx.request_rpc is not None:
        rpc_fn = ctx.request_rpc

        async def _rpc_exec(aid: str, *, aweme_type: int = 0, uid: str = "") -> tuple[bool, int, str]:
            res = await rpc_fn(
                "UNFAVORITE",
                {"aweme_id": str(aid), "aweme_type": int(aweme_type or 0), "uid": str(uid or "")},
                "douyin_unfavorite_result",
                20.0,
            )
            return (
                bool(res.get("ok")),
                int(res.get("status_code", -1)),
                str(res.get("message") or res.get("error") or ""),
            )

        cdp_executor = _rpc_exec
    else:
        crawl_mode = (
            str(((config.get("crawler") or {}).get("crawl_mode") or "browser")).strip().lower()
            if isinstance(config, dict)
            else "browser"
        )
        if crawl_mode == "api":
            cookie_str = str(((config.get("auth") or {}).get("cookies") or "")).strip() if isinstance(config, dict) else ""
            if inspect_douyin_cookies(cookie_str).get("logged_in"):
                instant_channel = "api"
                proxy, use_system_proxy = resolve_plugin_proxy_settings(config if isinstance(config, dict) else None)
                try:
                    api_delay = max(0.0, min(15.0, float((config.get("crawler") or {}).get("api_delay", 1.2))))
                except (TypeError, ValueError):
                    api_delay = 1.2

                async def _api_exec(aid: str, *, aweme_type: int = 0, uid: str = "") -> tuple[bool, int, str]:
                    client = DouyinApiClient(
                        cookie_str,
                        proxy=proxy,
                        use_system_proxy=use_system_proxy,
                        api_delay=api_delay,
                    )
                    try:
                        return await client.uncollect_aweme(aid, aweme_type=aweme_type, uid=uid)
                    finally:
                        await client.aclose()

                cdp_executor = _api_exec
        else:
            addr, user_dir, profile = _resolve_douyin_browser_opts(config)
            hub = get_active_cdp_hub()
            if hub is not None and hub.has_connected_upstream(addr, user_dir):
                instant_channel = "hub"

                async def _hub_exec(aid: str, *, aweme_type: int = 0, uid: str = "") -> tuple[bool, int, str]:
                    q_params: dict[str, Any] = {"device_platform": "webapp", "aid": "6383"}
                    if uid:
                        q_params["uid"] = uid
                    path = f"/aweme/v1/web/aweme/collect/?{urlencode(q_params)}"
                    form_data = {
                        "action": "0",
                        "aweme_id": str(aid),
                        "aweme_type": str(int(aweme_type or 0)),
                    }
                    return await _post_douyin_via_connected_hub(
                        path,
                        form_data=form_data,
                        chrome_debug_addr=addr,
                        chrome_user_path=user_dir,
                        chrome_profile=profile,
                    )

                cdp_executor = _hub_exec

    return await unfavorite_douyin_work(
        work_id,
        aweme_type=aweme_type,
        uid=dy_uid,
        pending_queue_path=queue_path,
        cdp_executor=cdp_executor,
        instant_channel=instant_channel,
    )


def load_douyin_pending_moves(
    path: str = DEFAULT_DOUYIN_PENDING_MOVE_PATH,
) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []
    items = raw if isinstance(raw, list) else (raw.get("items") if isinstance(raw, dict) else [])
    by_aid: dict[str, dict[str, Any]] = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        aid = str(it.get("aweme_id") or "").strip()
        to_cid = str(it.get("to_collects_id") or "").strip()
        if not aid or not to_cid:
            continue
        by_aid[aid] = {
            "aweme_id": aid,
            "to_collects_id": to_cid,
            "to_collects_name": str(it.get("to_collects_name") or to_cid).strip() or to_cid,
            "from_collects_id": str(it.get("from_collects_id") or "").strip(),
            "created_at": int(it.get("created_at") or 0),
        }
    return list(by_aid.values())


def enqueue_douyin_pending_move(
    aweme_id: str,
    *,
    to_collects_id: str,
    to_collects_name: str,
    from_collects_id: str = "",
    path: str = DEFAULT_DOUYIN_PENDING_MOVE_PATH,
) -> list[dict[str, Any]]:
    aid = str(aweme_id or "").strip()
    to_cid = str(to_collects_id or "").strip()
    items = load_douyin_pending_moves(path)
    if not aid or not to_cid:
        return items
    filtered = [it for it in items if it["aweme_id"] != aid]
    filtered.append(
        {
            "aweme_id": aid,
            "to_collects_id": to_cid,
            "to_collects_name": str(to_collects_name or to_cid).strip() or to_cid,
            "from_collects_id": str(from_collects_id or "").strip(),
            "created_at": int(time.time()),
        }
    )
    _atomic_write_json(path, filtered)
    return filtered


def list_favorite_folders(
    config: dict[str, Any],
    db_creators: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """合并抖音 known_collects 与本地库自定义收藏夹分组（排除未分组默认收藏作为移入目标）。"""
    db_by_cid: dict[str, dict[str, Any]] = {}
    for c in db_creators or []:
        handle = str(c.get("handle") or "").strip()
        if not handle.lower().startswith("favorites_"):
            continue
        cid = str(c.get("external_id") or "").strip() or handle[len("favorites_") :]
        if cid:
            db_by_cid[cid] = c

    known = (config.get("crawler") or {}).get("known_collects") if isinstance(config, dict) else []
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _append(cid: str, name: str, db_row: dict[str, Any] | None) -> None:
        clean_cid = str(cid or "").strip()
        if not clean_cid or clean_cid in seen:
            return
        seen.add(clean_cid)
        eff_name = (
            str(name or "").strip()
            or (str(db_row.get("display_name") or "").strip() if db_row else "")
            or clean_cid
        )
        safe_dir = sanitize_filename(eff_name, fallback=clean_cid, max_len=60)
        folder_rel = (
            str(db_row.get("folder_rel_path") or "").replace("\\", "/").strip("/")
            if db_row
            else ""
        ) or f"收藏夹/{safe_dir}"
        merged.append(
            {
                "folder_id": clean_cid,
                "name": eff_name,
                "handle": f"favorites_{clean_cid}",
                "folder_rel_path": folder_rel,
                "external_id": clean_cid,
                "group_name": "收藏夹",
                "group_type": "favorites",
                "favcat": -1,
                "favcat_name": eff_name,
                "creator_id": int(db_row["id"]) if db_row and db_row.get("id") else None,
                "can_be_target": True,
                "work_count": int(db_row.get("work_count") or 0) if db_row else 0,
            }
        )

    for item in known or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or item.get("collects_id_str") or item.get("collects_id") or "").strip()
        if not cid:
            continue
        _append(cid, str(item.get("name") or item.get("collects_name") or ""), db_by_cid.get(cid))

    for cid, db_row in db_by_cid.items():
        _append(cid, str(db_row.get("display_name") or ""), db_row)

    return merged


async def move_favorite_work(
    work_detail: dict[str, Any],
    target_folder: dict[str, Any],
    config: dict[str, Any],
    ctx: MoveFavoriteContext,
    *,
    cdp_executor: Callable[..., Awaitable[tuple[bool, int, str]]] | None = None,
) -> dict[str, Any]:
    """
    抖音三段式混合模式移动收藏夹：
    1. 抖音爬虫运行中：优先复用已有爬虫通道通过 MOVE_FAVORITE RPC 即时移入目标收藏夹；
    2. 爬虫未运行但 Core CDP Hub 已连接调试浏览器：直接借用已保活 Hub 连接在抖音页上下文即时执行；
    3. 浏览器未连接或即时执行未完成：绝不主动探测/建连 Chrome 9222，直接原子入队
       pending_move_favorite.json，由本地先行移动并在下次抖音抓取前自动同步至远端。
    """
    aweme_id = str(work_detail.get("work_id") or "").strip()
    if not aweme_id or not aweme_id.isdigit():
        raise OnlineActionError(f"无效的抖音作品 ID: {aweme_id}")

    to_cid = str(target_folder.get("folder_id") or target_folder.get("external_id") or "").strip()
    to_name = str(target_folder.get("name") or to_cid).strip() or to_cid
    if not to_cid:
        raise OnlineActionError("缺少有效的抖音目标收藏夹 ID")

    cur_handle = str(work_detail.get("creator_handle") or "").strip()
    from_cid = ""
    if cur_handle.lower().startswith("favorites_"):
        from_cid = str(work_detail.get("creator_external_id") or "").strip() or cur_handle[len("favorites_") :]

    queue_path = (
        str(Path(ctx.plugin_dir) / "data" / "pending_move_favorite.json")
        if ctx.plugin_dir
        else DEFAULT_DOUYIN_PENDING_MOVE_PATH
    )

    eff_exec = cdp_executor
    if eff_exec is None and ctx.has_running_instance and ctx.has_running_instance() and ctx.request_rpc is not None:
        rpc_fn = ctx.request_rpc

        async def _rpc_exec(
            aid: str,
            *,
            to_collects_id: str,
            to_collects_name: str,
            from_collects_id: str = "",
        ) -> tuple[bool, int, str]:
            res = await rpc_fn(
                "MOVE_FAVORITE",
                {
                    "aweme_id": str(aid),
                    "to_collects_id": str(to_collects_id),
                    "to_collects_name": str(to_collects_name),
                    "from_collects_id": str(from_collects_id),
                },
                "douyin_move_favorite_result",
                20.0,
            )
            return (
                bool(res.get("ok")),
                int(res.get("status_code", -1)),
                str(res.get("message") or res.get("error") or ""),
            )

        eff_exec = _rpc_exec
    elif eff_exec is None:
        crawl_mode = (
            str(((config.get("crawler") or {}).get("crawl_mode") or "browser")).strip().lower()
            if isinstance(config, dict)
            else "browser"
        )
        if crawl_mode == "api":
            cookie_str = str(((config.get("auth") or {}).get("cookies") or "")).strip() if isinstance(config, dict) else ""
            if inspect_douyin_cookies(cookie_str).get("logged_in"):
                proxy, use_system_proxy = resolve_plugin_proxy_settings(config if isinstance(config, dict) else None)
                try:
                    api_delay = max(0.0, min(15.0, float((config.get("crawler") or {}).get("api_delay", 1.2))))
                except (TypeError, ValueError):
                    api_delay = 1.2

                async def _api_move_exec(
                    aid: str,
                    *,
                    to_collects_id: str,
                    to_collects_name: str,
                    from_collects_id: str = "",
                ) -> tuple[bool, int, str]:
                    client = DouyinApiClient(
                        cookie_str,
                        proxy=proxy,
                        use_system_proxy=use_system_proxy,
                        api_delay=api_delay,
                    )
                    try:
                        return await client.move_aweme_to_collect(
                            aid,
                            to_collects_id=to_collects_id,
                            to_collects_name=to_collects_name,
                            from_collects_id=from_collects_id,
                        )
                    finally:
                        await client.aclose()

                eff_exec = _api_move_exec
        else:
            addr, user_dir, profile = _resolve_douyin_browser_opts(config)
            hub = get_active_cdp_hub()
            if hub is not None and hub.has_connected_upstream(addr, user_dir):

                async def _hub_move_exec(
                    aid: str,
                    *,
                    to_collects_id: str,
                    to_collects_name: str,
                    from_collects_id: str = "",
                ) -> tuple[bool, int, str]:
                    q_params: dict[str, Any] = {
                        "device_platform": "webapp",
                        "aid": "6383",
                        "collects_name": str(to_collects_name or to_collects_id),
                        "item_ids": str(aid),
                        "item_type": "2",
                        "move_collects_list": str(to_collects_id),
                        "to_collects_id": str(to_collects_id),
                        "update_collects_sort": "true",
                    }
                    if from_collects_id and str(from_collects_id) != str(to_collects_id):
                        q_params["from_collects_id"] = str(from_collects_id)
                    path = f"/aweme/v1/web/collects/video/move/?{urlencode(q_params)}"
                    return await _post_douyin_via_connected_hub(
                        path,
                        chrome_debug_addr=addr,
                        chrome_user_path=user_dir,
                        chrome_profile=profile,
                        batch_stack=ctx.batch_stack,
                        batch_state=ctx.batch_state,
                    )

                eff_exec = _hub_move_exec

    patch = {"collects_id": to_cid, "collects_name": to_name}
    fallback_msg = ""
    if eff_exec is not None:
        try:
            ok, sc, msg = await eff_exec(
                aweme_id,
                to_collects_id=to_cid,
                to_collects_name=to_name,
                from_collects_id=from_cid,
            )
            if ok:
                return {
                    "ok": True,
                    "source": "douyin",
                    "work_id": aweme_id,
                    "mode": "instant",
                    "queued": False,
                    "message": f"已实时同步移动至「{to_name}」",
                    "extra_metadata_patch": patch,
                }
            if sc == 429 or "429" in str(msg):
                raise OnlineActionError("抖音触发频率限制 (429)，已中止批量移动")
        except OnlineActionError:
            raise
        except DouyinVerificationRequiredError:
            fallback_msg = f"已移至「{to_name}」（抖音触发人机验证，远端已加入待办，完成验证后同步）"
        except DouyinAuthError:
            fallback_msg = f"已移至「{to_name}」（抖音登录态已失效，远端已加入待办，请重新同步 Cookie）"
        except Exception:
            pass

    await asyncio.to_thread(
        enqueue_douyin_pending_move,
        aweme_id,
        to_collects_id=to_cid,
        to_collects_name=to_name,
        from_collects_id=from_cid,
        path=queue_path,
    )
    return {
        "ok": True,
        "source": "douyin",
        "work_id": aweme_id,
        "mode": "queued",
        "queued": True,
        "message": fallback_msg or f"已移至「{to_name}」（远端已加入待办，下次抖音抓取时自动同步）",
        "extra_metadata_patch": patch,
    }
