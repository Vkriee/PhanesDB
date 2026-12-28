"""抖音插件配置加载、sec_user_id 归一化、原子持久化与待办取消收藏队列 (plugins/douyin/config.py)。"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from typing import Any

from core.plugin_sdk import load_plugin_config, resolve_plugin_library_path

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")
DATA_DIR = os.path.join(PLUGIN_DIR, "data")
PENDING_UNFAVORITE_PATH = os.path.join(DATA_DIR, "pending_unfavorite.json")
PENDING_MOVE_FAVORITE_PATH = os.path.join(DATA_DIR, "pending_move_favorite.json")
DB_PATH = os.path.join(DATA_DIR, "douyin.db")

MODE_UPDATE = "update"
MODE_TRAVERSE = "traverse"
CRAWL_MODE_BROWSER = "browser"
CRAWL_MODE_API = "api"
VALID_CRAWL_MODES = (CRAWL_MODE_BROWSER, CRAWL_MODE_API)
VALID_VIDEO_QUALITIES = ("orig", "1080p", "720p", "540p")

# 匹配抖音主页 URL 或直接粘贴的 sec_user_id（如 MS4wLjABAAAA...）
_DOUYIN_USER_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m|v)\.)?(?:douyin|iesdouyin)\.com/"
    r"(?:share/)?user/([A-Za-z0-9_\-]{12,160})(?:[/?#\s]|$)",
    re.IGNORECASE,
)
_DOUYIN_SEC_UID_RE = re.compile(r"^(MS4wLjABAAAA[A-Za-z0-9_\-]{8,148})$")
_DOUYIN_SEC_UID_QUERY_RE = re.compile(r"[?&]sec_u(?:ser_)?id=([A-Za-z0-9_\-]{12,160})(?:&|#|$)", re.IGNORECASE)

# 模块级运行时配置（reload() 填充）
run_mode: str = MODE_UPDATE
library_path: str = ""
chrome_user_path: str = ""
chrome_path: str = ""
creators: list[str] = []

auth_uid: str = ""
auth_sec_uid: str = ""
auth_account_name: str = ""
auth_account_status: str = "未登录"
auth_cookies: str = ""
cookie_updated_at: int = 0

chrome_debug_addr: str = "127.0.0.1:9222"
chrome_profile: str = ""
chrome_max_tabs: int = 2
stub_browser_images: bool = True
block_browser_videos: bool = True
activate_tab_on_stall: bool = False

crawl_mode: str = CRAWL_MODE_BROWSER
api_delay: float = 1.2
auto_run_update_on_startup: bool = False
crawl_favorites: bool = True
traverse_skip_favorites: bool = False
crawl_uncategorized_favorites: bool = True
disabled_collects_ids: set[str] = set()
known_collects: list[dict[str, Any]] = []
video_quality: str = "orig"
allow_quality_downgrade: bool = True
image_quality: str = "orig"
tab_switch_delay: float = 6.0
scroll_delay: float = 1.8
artist_rest_every: int = 10
artist_rest_min: float = 12.0
artist_rest_max: float = 22.0
update_stop_batches: int = 2
stall_timeout: float = 28.0
end_confirm_timeout: float = 8.0


def normalize_sec_user_id(raw: str) -> str:
    """从抖音主页链接、分享参数或裸 sec_user_id 中提取标准化的 sec_user_id。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    # 兼容整段抖音分享文案中嵌入 URL
    m_url = _DOUYIN_USER_URL_RE.search(text)
    if m_url:
        uid = m_url.group(1).strip()
        return "" if uid.lower() == "self" else uid
    m_q = _DOUYIN_SEC_UID_QUERY_RE.search(text)
    if m_q:
        uid = m_q.group(1).strip()
        return "" if uid.lower() == "self" else uid
    m_raw = _DOUYIN_SEC_UID_RE.match(text)
    if m_raw:
        return m_raw.group(1)
    # 兜底：若用户直接输入不含空白/斜杠的较长 sec_user_id 字符串
    if re.fullmatch(r"[A-Za-z0-9_\-]{16,160}", text) and text.lower() != "self":
        return text
    return ""


def normalize_creator_targets(raw_list: list[Any] | None) -> list[str]:
    """批量提取并按首次出现顺序去重 sec_user_id 列表。"""
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list or []:
        uid = normalize_sec_user_id(str(item or ""))
        if uid and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def atomic_write_json(path: str, payload: Any) -> None:
    """原子写入 JSON 文件（.tmp -> os.replace）。"""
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


def reload(plugin_dir: str | None = None) -> dict[str, Any]:
    """重新读取抖音插件配置并刷新模块级变量（缺失 config.json 时回退 default_config.json，不自动写盘）。"""
    global run_mode, library_path, chrome_user_path, chrome_path, creators
    global auth_uid, auth_sec_uid, auth_account_name, auth_account_status, auth_cookies, cookie_updated_at
    global chrome_debug_addr, chrome_profile, chrome_max_tabs, stub_browser_images, block_browser_videos, activate_tab_on_stall
    global crawl_mode, api_delay, auto_run_update_on_startup, crawl_favorites, traverse_skip_favorites, crawl_uncategorized_favorites
    global disabled_collects_ids, known_collects, video_quality, allow_quality_downgrade, image_quality
    global tab_switch_delay, scroll_delay, artist_rest_every, update_stop_batches

    pdir = plugin_dir or PLUGIN_DIR
    cfg = load_plugin_config(pdir)

    raw_mode = str(cfg.get("run_mode") or MODE_UPDATE).strip().lower()
    run_mode = raw_mode if raw_mode in (MODE_UPDATE, MODE_TRAVERSE) else MODE_UPDATE

    paths = cfg.get("paths") or {}
    library_path = resolve_plugin_library_path(pdir, cfg)
    chrome_user_path = str(paths.get("chrome_user_path") or "").strip()
    chrome_path = str(paths.get("chrome_path") or "").strip()

    targets = cfg.get("targets") or {}
    creators = normalize_creator_targets(targets.get("creators"))

    auth = cfg.get("auth") or {}
    auth_uid = str(auth.get("uid") or "").strip()
    auth_sec_uid = str(auth.get("sec_uid") or "").strip()
    auth_account_name = str(auth.get("account_name") or "").strip()
    auth_account_status = str(auth.get("account_status") or "未登录").strip()
    auth_cookies = str(auth.get("cookies") or "").strip()
    try:
        cookie_updated_at = int(auth.get("cookie_updated_at") or 0)
    except (TypeError, ValueError):
        cookie_updated_at = 0

    br = cfg.get("browser") or {}
    chrome_debug_addr = str(br.get("chrome_debug_addr") or "127.0.0.1:9222").strip()
    chrome_profile = str(br.get("chrome_profile") or "").strip()
    chrome_max_tabs = max(1, min(4, int(br.get("chrome_max_tabs") or 2)))
    stub_browser_images = bool(br.get("stub_browser_images", True))
    block_browser_videos = bool(br.get("block_browser_videos", True))
    activate_tab_on_stall = bool(br.get("activate_tab_on_stall", False))

    cr = cfg.get("crawler") or {}
    raw_crawl_mode = str(cr.get("crawl_mode") or CRAWL_MODE_BROWSER).strip().lower()
    crawl_mode = raw_crawl_mode if raw_crawl_mode in VALID_CRAWL_MODES else CRAWL_MODE_BROWSER
    try:
        api_delay = max(0.2, min(15.0, float(cr.get("api_delay", 1.2))))
    except (TypeError, ValueError):
        api_delay = 1.2
    auto_run_update_on_startup = bool(cr.get("auto_run_update_on_startup", False))
    crawl_favorites = bool(cr.get("crawl_favorites", True))
    traverse_skip_favorites = bool(cr.get("traverse_skip_favorites", False))
    crawl_uncategorized_favorites = bool(cr.get("crawl_uncategorized_favorites", True))
    disabled_collects_ids = {
        str(cid).strip() for cid in (cr.get("disabled_collects_ids") or []) if str(cid).strip()
    }
    known_collects = [c for c in (cr.get("known_collects") or []) if isinstance(c, dict)]

    vq = str(cr.get("video_quality") or "orig").strip().lower()
    video_quality = vq if vq in VALID_VIDEO_QUALITIES else "orig"
    allow_quality_downgrade = bool(cr.get("allow_quality_downgrade", True))
    image_quality = str(cr.get("image_quality") or "orig").strip().lower() or "orig"
    tab_switch_delay = max(0.5, float(cr.get("tab_switch_delay", 6.0)))
    scroll_delay = max(0.3, float(cr.get("scroll_delay", 1.8)))
    artist_rest_every = max(0, int(cr.get("artist_rest_every", 10)))
    update_stop_batches = max(1, int(cr.get("update_stop_batches", 2)))

    return cfg


def reload_auth_cookies(config_path: str = CONFIG_PATH) -> str:
    """从磁盘重新读取 config.json 中的 auth.cookies 与时间戳（用于人工验证恢复后热重载）。"""
    global auth_cookies, cookie_updated_at
    if not os.path.isfile(config_path):
        return auth_cookies
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return auth_cookies
    auth = raw.get("auth") if isinstance(raw, dict) and isinstance(raw.get("auth"), dict) else {}
    auth_cookies = str(auth.get("cookies") or "").strip()
    try:
        cookie_updated_at = int(auth.get("cookie_updated_at") or 0)
    except (TypeError, ValueError):
        cookie_updated_at = 0
    return auth_cookies


def persist_auth_state(
    *,
    uid: str | None = None,
    sec_uid: str | None = None,
    account_name: str | None = None,
    account_status: str | None = None,
    config_path: str = CONFIG_PATH,
) -> dict[str, Any]:
    """原子更新 config.json 中的 auth 字段（绝不覆盖其它配置项及已保存的 Cookies）。"""
    global auth_uid, auth_sec_uid, auth_account_name, auth_account_status
    cfg = load_plugin_config(os.path.dirname(os.path.abspath(config_path)))
    auth = dict(cfg.get("auth") or {})
    if uid is not None and uid.strip():
        auth["uid"] = uid.strip()
        auth_uid = uid.strip()
    if sec_uid is not None and sec_uid.strip():
        auth["sec_uid"] = sec_uid.strip()
        auth_sec_uid = sec_uid.strip()
    if account_name is not None and account_name.strip():
        auth["account_name"] = account_name.strip()
        auth_account_name = account_name.strip()
    if account_status is not None:
        auth["account_status"] = account_status
        auth_account_status = account_status
    cfg["auth"] = auth
    atomic_write_json(config_path, cfg)
    return auth


def persist_known_collects(
    collects: list[dict[str, Any]],
    *,
    config_path: str = CONFIG_PATH,
) -> None:
    """将最近拉取到的收藏夹分组元信息原子缓存至 config.json，供前端收藏夹子页展示开关。"""
    global known_collects
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in collects:
        cid = str(c.get("id") or c.get("collects_id_str") or "").strip()
        name = str(c.get("name") or c.get("collects_name") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        normalized.append(
            {
                "id": cid,
                "name": name or cid,
                "total_number": int(c.get("total_number") or 0),
                "cover_url": str(c.get("cover_url") or ""),
            }
        )
    known_collects = normalized
    cfg = load_plugin_config(os.path.dirname(os.path.abspath(config_path)))
    cr = dict(cfg.get("crawler") or {})
    cr["known_collects"] = normalized
    cfg["crawler"] = cr
    atomic_write_json(config_path, cfg)


def load_pending_unfavorites(path: str = PENDING_UNFAVORITE_PATH) -> list[dict[str, Any]]:
    """读取待办取消在线收藏队列，按 aweme_id 去重并容错损坏文件。"""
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


def save_pending_unfavorites(items: list[dict[str, Any]], path: str = PENDING_UNFAVORITE_PATH) -> None:
    """原子写回待办取消在线收藏队列（按 aweme_id 去重）。"""
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        aid = str(it.get("aweme_id") or "").strip()
        if not aid or aid in seen:
            continue
        seen.add(aid)
        deduped.append(
            {
                "aweme_id": aid,
                "aweme_type": int(it.get("aweme_type") or 0),
                "created_at": int(it.get("created_at") or int(time.time())),
            }
        )
    atomic_write_json(path, deduped)


def enqueue_pending_unfavorite(
    aweme_id: str,
    aweme_type: int = 0,
    path: str = PENDING_UNFAVORITE_PATH,
) -> list[dict[str, Any]]:
    """向待办取消在线收藏队列原子追加一条去重记录。"""
    aid = str(aweme_id or "").strip()
    items = load_pending_unfavorites(path)
    if not aid:
        return items
    if not any(it["aweme_id"] == aid for it in items):
        items.append({"aweme_id": aid, "aweme_type": int(aweme_type or 0), "created_at": int(time.time())})
        save_pending_unfavorites(items, path)
    return items


def load_pending_moves(path: str = PENDING_MOVE_FAVORITE_PATH) -> list[dict[str, Any]]:
    """读取待办移动收藏夹队列，按 aweme_id 去重并保留最新目标收藏夹。"""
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


def save_pending_moves(items: list[dict[str, Any]], path: str = PENDING_MOVE_FAVORITE_PATH) -> None:
    """原子写回待办移动收藏夹队列（按 aweme_id 去重覆盖最新目标）。"""
    by_aid: dict[str, dict[str, Any]] = {}
    for it in items:
        aid = str(it.get("aweme_id") or "").strip()
        to_cid = str(it.get("to_collects_id") or "").strip()
        if not aid or not to_cid:
            continue
        by_aid[aid] = {
            "aweme_id": aid,
            "to_collects_id": to_cid,
            "to_collects_name": str(it.get("to_collects_name") or to_cid).strip() or to_cid,
            "from_collects_id": str(it.get("from_collects_id") or "").strip(),
            "created_at": int(it.get("created_at") or int(time.time())),
        }
    atomic_write_json(path, list(by_aid.values()))


def enqueue_pending_move(
    aweme_id: str,
    *,
    to_collects_id: str,
    to_collects_name: str,
    from_collects_id: str = "",
    path: str = PENDING_MOVE_FAVORITE_PATH,
) -> list[dict[str, Any]]:
    """向待办移动收藏夹队列原子写入/更新一条记录。"""
    aid = str(aweme_id or "").strip()
    to_cid = str(to_collects_id or "").strip()
    items = load_pending_moves(path)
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
    save_pending_moves(filtered, path)
    return filtered


def _sec_uid_for_config(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or text.startswith("#"):
        return ""
    return normalize_sec_user_id(text)


def inspect_folder_config_link(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else {}
    crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
    targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
    handle = str(creator_info.get("handle") or "").strip()
    low = handle.lower()
    if low == "favorites":
        active = bool(crawler.get("crawl_uncategorized_favorites", True))
        return {"in_target_list": active, "summary": "默认收藏同步" if active else "", "kind": "uncategorized_favorites" if active else "none"}
    if low.startswith("favorites_"):
        cid = handle[len("favorites_") :].strip()
        disabled = {str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()}
        active = bool(cid and cid not in disabled)
        return {"in_target_list": active, "summary": f"收藏夹同步 ({creator_info.get('display_name') or cid})" if active else "", "kind": "collect" if active else "none"}
    keys = {k.lower() for k in (handle, str(creator_info.get("external_id") or "").strip()) if k}
    for entry in (targets.get("creators") or []):
        raw_e = str(entry or "").strip()
        sec = _sec_uid_for_config(raw_e) or raw_e
        if raw_e.lower() in keys or sec.lower() in keys:
            return {"in_target_list": True, "summary": f"创作者监控列表 ({creator_info.get('display_name') or handle})", "kind": "creator"}
    return {"in_target_list": False, "summary": "", "kind": "none"}


def unlink_folder_from_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else {}
    crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
    targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
    handle = str(creator_info.get("handle") or "").strip()
    low = handle.lower()
    if low == "favorites":
        if not bool(crawler.get("crawl_uncategorized_favorites", True)):
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        return {
            "changed": True,
            "config_patch": {"crawler": {"crawl_uncategorized_favorites": False}},
            "restore_payload": {"kind": "uncategorized_favorites", "disabled_uncategorized": True},
            "summary": "已关闭默认收藏自动同步",
        }
    if low.startswith("favorites_"):
        cid = handle[len("favorites_") :].strip()
        if not cid:
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        disabled = [str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()]
        if cid in disabled:
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        disabled.append(cid)
        return {
            "changed": True,
            "config_patch": {"crawler": {"disabled_collects_ids": disabled}},
            "restore_payload": {"kind": "collect", "collect_id": cid, "label": str(creator_info.get("display_name") or "")},
            "summary": f"已取消勾选收藏夹「{creator_info.get('display_name') or cid}」同步",
        }
    keys = {k.lower() for k in (handle, str(creator_info.get("external_id") or "").strip()) if k}
    cur_list = [str(x).strip() for x in (targets.get("creators") or []) if str(x).strip()]
    kept: list[str] = []
    removed: list[str] = []
    for entry in cur_list:
        sec = _sec_uid_for_config(entry) or entry
        if entry.lower() in keys or sec.lower() in keys:
            removed.append(entry)
        else:
            kept.append(entry)
    if not removed:
        return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
    return {
        "changed": True,
        "config_patch": {"targets": {"creators": kept}},
        "restore_payload": {"kind": "creator", "removed_entries": removed},
        "summary": f"已从创作者监控列表移除 {creator_info.get('display_name') or handle}",
    }


def relink_folder_to_config(restore_payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    rp = restore_payload if isinstance(restore_payload, dict) else {}
    cfg = config if isinstance(config, dict) else {}
    crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
    targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
    kind = str(rp.get("kind") or "").strip().lower()
    if kind == "uncategorized_favorites" or rp.get("disabled_uncategorized"):
        if bool(crawler.get("crawl_uncategorized_favorites", False)):
            return {"changed": False, "config_patch": {}, "summary": ""}
        return {"changed": True, "config_patch": {"crawler": {"crawl_uncategorized_favorites": True}}, "summary": "已重新开启默认收藏自动同步"}
    if kind == "collect" or rp.get("collect_id"):
        cid = str(rp.get("collect_id") or "").strip()
        disabled = [str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()]
        if not cid or cid not in disabled:
            return {"changed": False, "config_patch": {}, "summary": ""}
        new_disabled = [x for x in disabled if x != cid]
        return {"changed": True, "config_patch": {"crawler": {"disabled_collects_ids": new_disabled}}, "summary": f"已重新勾选收藏夹「{rp.get('label') or cid}」同步"}
    entries = [str(x).strip() for x in (rp.get("removed_entries") or []) if str(x).strip()]
    if entries:
        cur_list = [str(x).strip() for x in (targets.get("creators") or []) if str(x).strip()]
        existing_low = {x.lower() for x in cur_list}
        added: list[str] = []
        for e in entries:
            if e.lower() not in existing_low:
                cur_list.append(e)
                existing_low.add(e.lower())
                added.append(e)
        if added:
            return {"changed": True, "config_patch": {"targets": {"creators": cur_list}}, "summary": f"已重新加入创作者监控列表 ({len(added)} 项)"}
    return {"changed": False, "config_patch": {}, "summary": ""}


# 模块导入时加载默认/当前配置
reload()
