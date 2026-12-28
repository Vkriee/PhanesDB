"""
统一配置加载与持久化模块：
所有用户可配置项已合并至同目录的 config.json，本模块提供：
- 原子读写与默认值补全（load_config / save_config / reload）
- 与全项目完全兼容的模块级属性（library_path / medias / crawl_likes / scroll_delay 等）
- 两种运行模式常量：TRAVERSE（遍历）、UPDATE（增量）
"""

from __future__ import annotations

from collections.abc import Iterable, MutableSet
import copy
import json
import os
import re
import sys
import time
from typing import Any

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(PROJECT_DIR, "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.plugin_sdk import apply_global_plugin_fallback, resolve_plugin_library_path

CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_DIR, "default_config.json")

TRAVERSE = 0
UPDATE = 1

MODE_TRAVERSE = "traverse"
MODE_UPDATE = "update"
VALID_MODES = (MODE_TRAVERSE, MODE_UPDATE)

CRAWL_MODE_BROWSER = "browser"
CRAWL_MODE_API = "api"
VALID_CRAWL_MODES = (CRAWL_MODE_BROWSER, CRAWL_MODE_API)

DEFAULT_CONFIG: dict[str, Any] = {
    "run_mode": MODE_UPDATE,
    "paths": {
        "library_path": "",
        "chrome_user_path": "",
        "chrome_path": "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    },
    "targets": {
        "medias": [],
        "media_types": {},
    },
    "auth": {
        "cookies": "",
        "uid": "",
        "account_name": "",
        "account_status": "未登录",
        "cookie_updated_at": 0,
    },
    "browser": {
        "chrome_debug_addr": "",
        "chrome_max_tabs": 1,
        "stub_browser_images": None,
        "block_browser_videos": None,
        "activate_tab_on_stall": True,
    },
    "crawler": {
        "crawl_mode": CRAWL_MODE_BROWSER,
        "crawl_likes": True,
        "traverse_skip_likes": False,
        "tab_switch_delay": 15.0,
        "scroll_delay": 2.4,
        "artist_rest_every": 8,
        "artist_rest_min": 15.0,
        "artist_rest_max": 26.0,
        "human_rest_every_pages": 10,
        "human_rest_min": 5.0,
        "human_rest_max": 9.5,
        "scroll_timeout": 35.0,
        "end_confirm_timeout": 8.0,
        "inflight_timeout": 45.0,
        "page_load_timeout": 25.0,
        "image_quality": "orig",
        "update_stop_batches": 1,
        "max_rate_limit_wait": 900.0,
    },
    "downloader": {
        "concurrency": 32,
        "concurrency_per_host": None,
        "delay": 0.0,
        "randomize_delay": True,
        "retry_times": None,
        "retry_backoff": 1.0,
        "retry_status_codes": [429, 500, 502, 503, 504],
        "connect_timeout": None,
        "read_timeout": None,
        "write_timeout": 10.0,
        "pool_timeout": 30.0,
        "max_connections": 64,
        "max_keepalive_connections": 32,
        "stream_chunk_size": 65536,
        "use_system_proxy": None,
        "proxy": None,
        "log_level": "INFO",
    },
}

_X_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:x|twitter)\.com/([^/?#\s]+)", re.IGNORECASE)


def normalize_xid(raw: str) -> str:
    """自动清理 @ 前缀、主页链接和空白，提取标准 X 用户名"""
    text = (raw or "").strip()
    if not text or text.startswith("#"):
        return ""
    m = _X_URL_RE.match(text)
    if m:
        text = m.group(1)
    text = text.lstrip("@").strip().strip("/")
    if not text or text.lower() in ("home", "explore", "i", "search", "notifications", "messages"):
        return ""
    return text


class UniqueXidSet(MutableSet[str]):
    """
    大小写不敏感、自动清洗 @ 与主页链接、且保持插入顺序的 X 账号去重集合 (Set)。
    用于 config.medias，天然支持 set 的 add / discard / in / 集合运算与 JSON 序列化回写。
    """

    def __init__(self, iterable: Iterable[str] | str | None = None):
        self._items: dict[str, str] = {}
        if iterable is not None:
            if isinstance(iterable, str):
                for tok in re.split(r"[\r\n,;，；\s]+", iterable):
                    self.add(tok)
            else:
                for tok in iterable:
                    self.add(tok)

    def add(self, value: str) -> None:
        xid = normalize_xid(str(value)) if isinstance(value, str) else ""
        if not xid:
            return
        low = xid.lower()
        if low not in self._items:
            self._items[low] = xid

    def discard(self, value: str) -> None:
        xid = normalize_xid(str(value)) if isinstance(value, str) else ""
        key = (xid or str(value)).strip().lower()
        self._items.pop(key, None)

    def __contains__(self, value: object) -> bool:
        if not isinstance(value, str):
            return False
        xid = normalize_xid(value) or value.strip()
        return xid.lower() in self._items

    def __iter__(self):
        return iter(self._items.values())

    def __len__(self) -> int:
        return len(self._items)

    def to_list(self) -> list[str]:
        return list(self._items.values())

    def __repr__(self) -> str:
        return f"UniqueXidSet({self.to_list()!r})"


def parse_xid_set(items: str | Iterable[str] | None) -> UniqueXidSet:
    return UniqueXidSet(items)


def parse_xid_list(items: str | Iterable[str] | None) -> list[str]:
    """解析多行/逗号分隔文本或集合为去重保序的 X 用户名列表"""
    return UniqueXidSet(items).to_list()


_VALID_MEDIA_FILTERS = ("image", "video")


def normalize_media_types(raw_map: Any, valid_medias: Iterable[str] | None) -> dict[str, str]:
    """规范化 targets.media_types：清洗 @/URL、小写键名、仅保留 image/video 并裁剪无效目标"""
    if not isinstance(raw_map, dict):
        return {}
    valid_set = {
        x.lower()
        for x in (normalize_xid(str(m)) for m in (valid_medias or ()))
        if x
    }
    if not valid_set:
        return {}
    out: dict[str, str] = {}
    for k, v in raw_map.items():
        xid = normalize_xid(str(k))
        if not xid:
            continue
        low = xid.lower()
        if low not in valid_set:
            continue
        val = str(v or "").strip().lower()
        if val in _VALID_MEDIA_FILTERS:
            out[low] = val
        elif val == "all":
            out.pop(low, None)
    return out


def get_target_media_filter(xid: str) -> str:
    """按大小写不敏感匹配查询指定画师的媒体筛选模式（all / image / video）"""
    clean = normalize_xid(str(xid or "")).lower()
    if not clean:
        return "all"
    val = str(media_types.get(clean, "")).strip().lower()
    return val if val in _VALID_MEDIA_FILTERS else "all"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def get_default_config() -> dict[str, Any]:
    base = copy.deepcopy(DEFAULT_CONFIG)
    if os.path.isfile(DEFAULT_CONFIG_PATH):
        try:
            with open(DEFAULT_CONFIG_PATH, "r", encoding="utf-8") as f:
                raw_def = json.load(f)
            if isinstance(raw_def, dict):
                return _deep_merge(base, raw_def)
        except Exception:
            pass
    return base


def load_config(path: str | None = None, *, resolve_global: bool = True) -> dict[str, Any]:
    """读取并补全 config.json；若文件不存在则返回默认配置（优先以 default_config.json 为准）"""
    defaults = get_default_config()
    cfg_path = path or CONFIG_PATH
    if not os.path.isfile(cfg_path):
        return apply_global_plugin_fallback(defaults, project_root=_REPO_ROOT) if resolve_global else defaults
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return apply_global_plugin_fallback(defaults, project_root=_REPO_ROOT) if resolve_global else defaults
        merged = _deep_merge(defaults, raw)
    except Exception:
        return apply_global_plugin_fallback(defaults, project_root=_REPO_ROOT) if resolve_global else defaults

    mode = str(merged.get("run_mode", MODE_UPDATE)).strip().lower()
    merged["run_mode"] = mode if mode in VALID_MODES else MODE_UPDATE
    targets = merged["targets"]
    # 兼容 targets.Medias 与 targets.medias，统一通过 UniqueXidSet 自动去重；若磁盘文件含重复项则自动回写去重后的干净配置
    raw_medias_combined: list[str] = []
    if isinstance(targets.get("medias"), (list, set, tuple)):
        raw_medias_combined.extend(str(x) for x in targets["medias"])
    elif isinstance(targets.get("medias"), str):
        raw_medias_combined.append(targets["medias"])
    if "Medias" in targets:
        extra_m = targets.pop("Medias")
        if isinstance(extra_m, (list, set, tuple)):
            raw_medias_combined.extend(str(x) for x in extra_m)
        elif isinstance(extra_m, str):
            raw_medias_combined.append(extra_m)

    dedup_medias = parse_xid_set(raw_medias_combined).to_list()
    norm_media_types = normalize_media_types(targets.get("media_types"), dedup_medias)

    need_persist_dedup = (
        isinstance(raw.get("targets"), dict)
        and (
            "Medias" in raw["targets"]
            or raw["targets"].get("medias") != dedup_medias
        )
    )
    targets["medias"] = dedup_medias
    targets["media_types"] = norm_media_types
    targets.pop("likes", None)
    targets.pop("saved_medias_backup", None)

    if need_persist_dedup and os.path.isfile(cfg_path):
        try:
            tmp_p = f"{cfg_path}.dedup.tmp"
            with open(tmp_p, "w", encoding="utf-8") as wf:
                json.dump(merged, wf, ensure_ascii=False, indent=2)
                wf.write("\n")
            os.replace(tmp_p, cfg_path)
        except OSError:
            pass
    return apply_global_plugin_fallback(merged, project_root=_REPO_ROOT) if resolve_global else merged


def save_config(data: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    """原子写入 config.json 并刷新当前模块属性"""
    cfg_path = path or CONFIG_PATH
    merged = _deep_merge(get_default_config(), data)
    mode = str(merged.get("run_mode", MODE_UPDATE)).strip().lower()
    merged["run_mode"] = mode if mode in VALID_MODES else MODE_UPDATE
    merged["targets"].pop("Medias", None)
    merged["targets"].pop("likes", None)
    merged["targets"].pop("saved_medias_backup", None)
    dedup_medias = parse_xid_set(merged["targets"].get("medias", [])).to_list()
    merged["targets"]["medias"] = dedup_medias
    merged["targets"]["media_types"] = normalize_media_types(merged["targets"].get("media_types"), dedup_medias)

    tmp_path = f"{cfg_path}.tmp"
    os.makedirs(os.path.dirname(os.path.abspath(cfg_path)), exist_ok=True)
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, cfg_path)

    if os.path.normcase(os.path.abspath(cfg_path)) == os.path.normcase(os.path.abspath(CONFIG_PATH)):
        _apply_to_module(merged)
    return merged


# ===== 向后兼容的模块级配置属性 =====
_data: dict[str, Any] = {}

run_mode: str = MODE_UPDATE
load_json_method: int = UPDATE

library_path: str = DEFAULT_CONFIG["paths"]["library_path"]
chrome_user_path: str = DEFAULT_CONFIG["paths"]["chrome_user_path"]
chrome_path: str = DEFAULT_CONFIG["paths"]["chrome_path"]

medias: UniqueXidSet = UniqueXidSet()
media_types: dict[str, str] = {}
auth_account_name: str = ""
auth_uid: str = ""
auth_cookies: str = ""

chrome_debug_addr: str = "127.0.0.1:9222"
chrome_profile: str = ""
chrome_max_tabs: int = DEFAULT_CONFIG["browser"]["chrome_max_tabs"]
stub_browser_images: bool = True
block_browser_videos: bool = True
block_browser_media: bool = True
activate_tab_on_stall: bool = DEFAULT_CONFIG["browser"]["activate_tab_on_stall"]

crawl_mode: str = DEFAULT_CONFIG["crawler"]["crawl_mode"]
crawl_likes: bool = DEFAULT_CONFIG["crawler"]["crawl_likes"]
traverse_skip_likes: bool = DEFAULT_CONFIG["crawler"]["traverse_skip_likes"]
tab_switch_delay: float = DEFAULT_CONFIG["crawler"]["tab_switch_delay"]
scroll_delay: float = DEFAULT_CONFIG["crawler"]["scroll_delay"]
artist_rest_every: int = DEFAULT_CONFIG["crawler"]["artist_rest_every"]
artist_rest_min: float = DEFAULT_CONFIG["crawler"]["artist_rest_min"]
artist_rest_max: float = DEFAULT_CONFIG["crawler"]["artist_rest_max"]
human_rest_every_pages: int = DEFAULT_CONFIG["crawler"]["human_rest_every_pages"]
human_rest_min: float = DEFAULT_CONFIG["crawler"]["human_rest_min"]
human_rest_max: float = DEFAULT_CONFIG["crawler"]["human_rest_max"]
scroll_timeout: float = DEFAULT_CONFIG["crawler"]["scroll_timeout"]
end_confirm_timeout: float = DEFAULT_CONFIG["crawler"]["end_confirm_timeout"]
inflight_timeout: float = DEFAULT_CONFIG["crawler"]["inflight_timeout"]
page_load_timeout: float = DEFAULT_CONFIG["crawler"]["page_load_timeout"]
image_quality: str = DEFAULT_CONFIG["crawler"]["image_quality"]
update_stop_batches: int = DEFAULT_CONFIG["crawler"]["update_stop_batches"]
max_rate_limit_wait: float = DEFAULT_CONFIG["crawler"]["max_rate_limit_wait"]

downloader: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG["downloader"])


def _apply_to_module(data: dict[str, Any]) -> None:
    global _data, run_mode, load_json_method
    global library_path, chrome_user_path, chrome_path
    global medias, media_types, auth_account_name, auth_uid, auth_cookies
    global chrome_debug_addr, chrome_profile, chrome_max_tabs, stub_browser_images, block_browser_videos, block_browser_media, activate_tab_on_stall
    global crawl_mode, crawl_likes, traverse_skip_likes, tab_switch_delay, scroll_delay, artist_rest_every, artist_rest_min, artist_rest_max
    global human_rest_every_pages, human_rest_min, human_rest_max
    global scroll_timeout, end_confirm_timeout, inflight_timeout, page_load_timeout
    global image_quality, update_stop_batches, max_rate_limit_wait
    global downloader

    data = apply_global_plugin_fallback(data, project_root=_REPO_ROOT)
    _data = copy.deepcopy(data)
    run_mode = data["run_mode"]
    load_json_method = TRAVERSE if run_mode == MODE_TRAVERSE else UPDATE

    paths = data["paths"]
    library_path = resolve_plugin_library_path(PROJECT_DIR, data)
    chrome_user_path = str(paths["chrome_user_path"])
    chrome_path = str(paths["chrome_path"])

    targets = data["targets"]
    medias = UniqueXidSet(targets["medias"])
    media_types = normalize_media_types(targets.get("media_types"), medias)
    auth = data.get("auth") or {}
    auth_account_name = normalize_xid(str(auth.get("account_name") or ""))
    auth_uid = str(auth.get("uid") or "").strip()
    auth_cookies = str(auth.get("cookies") or "").strip()

    browser = data["browser"]
    chrome_debug_addr = str(browser["chrome_debug_addr"])
    chrome_profile = str(browser.get("chrome_profile") or "").strip()
    chrome_max_tabs = max(1, int(browser["chrome_max_tabs"]))
    stub_browser_images = bool(browser["stub_browser_images"])
    block_browser_videos = bool(browser["block_browser_videos"])
    block_browser_media = block_browser_videos
    activate_tab_on_stall = bool(browser["activate_tab_on_stall"])

    crawler = data["crawler"]
    raw_crawl_mode = str(crawler.get("crawl_mode") or CRAWL_MODE_BROWSER).strip().lower()
    crawl_mode = raw_crawl_mode if raw_crawl_mode in VALID_CRAWL_MODES else CRAWL_MODE_BROWSER
    crawl_likes = bool(crawler.get("crawl_likes", True))
    traverse_skip_likes = bool(crawler.get("traverse_skip_likes", False))
    tab_switch_delay = float(crawler["tab_switch_delay"])
    scroll_delay = float(crawler["scroll_delay"])
    artist_rest_every = max(0, int(crawler.get("artist_rest_every", 8)))
    artist_rest_min = float(crawler.get("artist_rest_min", 15.0))
    artist_rest_max = max(artist_rest_min, float(crawler.get("artist_rest_max", 26.0)))
    human_rest_every_pages = max(0, int(crawler["human_rest_every_pages"]))
    human_rest_min = float(crawler["human_rest_min"])
    human_rest_max = float(crawler["human_rest_max"])
    scroll_timeout = float(crawler["scroll_timeout"])
    end_confirm_timeout = float(crawler["end_confirm_timeout"])
    inflight_timeout = float(crawler["inflight_timeout"])
    page_load_timeout = float(crawler["page_load_timeout"])
    image_quality = str(crawler["image_quality"] or "orig")
    update_stop_batches = max(1, int(crawler["update_stop_batches"]))
    max_rate_limit_wait = float(crawler["max_rate_limit_wait"])

    downloader = copy.deepcopy(data["downloader"])


def _atomic_update_auth(patch: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    """将 auth 字段变更原子回写至 config.json，不覆盖其他配置项。"""
    cfg_path = path or CONFIG_PATH
    data: dict[str, Any] = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    auth = data.get("auth")
    if not isinstance(auth, dict):
        auth = {}
        data["auth"] = auth
    changed = False
    for k, v in patch.items():
        if auth.get(k) != v:
            auth[k] = v
            changed = True
    if changed or not os.path.isfile(cfg_path):
        tmp_path = f"{cfg_path}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(os.path.abspath(cfg_path)), exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp_path, cfg_path)
        except OSError:
            pass
    return auth


def persist_account_name(handle: str, path: str | None = None) -> str:
    """将自动解析出的当前登录账号 @screen_name 原子回写至 auth.account_name，不覆盖其他配置项。"""
    clean = normalize_xid(handle)
    if not clean:
        return ""
    _atomic_update_auth({"account_name": clean}, path=path)
    global auth_account_name
    auth_account_name = clean
    if isinstance(_data.get("auth"), dict):
        _data["auth"]["account_name"] = clean
    return clean


def persist_auth_cookies(
    cookie_header: str,
    *,
    uid: str = "",
    account_name: str = "",
    account_status: str = "",
    updated_at: int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """将爬取任务中顺便提取的 Twitter/X Cookies 原子回写至 config.json 并同步模块内存属性。"""
    clean_cookie = str(cookie_header or "").strip()
    clean_uid = str(uid or "").strip()
    clean_acct = normalize_xid(account_name) if account_name else ""
    patch: dict[str, Any] = {
        "cookies": clean_cookie,
        "cookie_updated_at": int(time.time() if updated_at is None else updated_at),
    }
    if clean_uid:
        patch["uid"] = clean_uid
    if clean_acct:
        patch["account_name"] = clean_acct
    if account_status:
        patch["account_status"] = str(account_status)
    saved_auth = _atomic_update_auth(patch, path=path)
    global auth_cookies, auth_uid, auth_account_name
    auth_cookies = clean_cookie
    if clean_uid:
        auth_uid = clean_uid
    if clean_acct:
        auth_account_name = clean_acct
    if isinstance(_data.get("auth"), dict):
        _data["auth"].update(patch)
    return saved_auth


def reload_auth_cookies(path: str | None = None) -> str:
    """重新从磁盘读取 config.json 中的 auth.cookies（及 uid/account_name）并同步至模块内存。"""
    global auth_cookies, auth_uid, auth_account_name
    cfg_path = path or CONFIG_PATH
    if not os.path.isfile(cfg_path):
        return auth_cookies
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return auth_cookies
    if not isinstance(raw, dict):
        return auth_cookies
    auth = raw.get("auth")
    if not isinstance(auth, dict):
        return auth_cookies
    latest_cookies = str(auth.get("cookies") or "").strip()
    auth_cookies = latest_cookies
    if "uid" in auth:
        latest_uid = str(auth.get("uid") or "").strip()
        if latest_uid:
            auth_uid = latest_uid
    if "account_name" in auth:
        latest_acct = normalize_xid(str(auth.get("account_name") or ""))
        if latest_acct:
            auth_account_name = latest_acct
    if isinstance(_data.get("auth"), dict):
        _data["auth"]["cookies"] = latest_cookies
        if auth_uid:
            _data["auth"]["uid"] = auth_uid
        if auth_account_name:
            _data["auth"]["account_name"] = auth_account_name
    return auth_cookies


def reload(path: str | None = None) -> dict[str, Any]:
    """重新从磁盘加载 config.json 并同步模块属性"""
    data = load_config(path)
    _apply_to_module(data)
    return data


def as_dict() -> dict[str, Any]:
    return copy.deepcopy(_data)


# 启动时立即加载 config.json
reload()
