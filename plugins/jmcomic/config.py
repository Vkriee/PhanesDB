"""JMComic 插件配置加载、全局回退、目标提取与日志脱敏工具 (plugins/jmcomic/config.py)。

职责：
1. 读取插件配置并将 `network` 留空项回退至全局 `plugins_global.network`
2. 统一解析本子车牌号 / 镜像站链接（单一事实来源，供 core_hooks 与 spider 复用）
3. 对日志与异常信息中的账号密码、Cookie / AVS / JWT 等敏感凭据进行脱敏
"""

from __future__ import annotations

import copy
import json
import os
import re
import uuid
from typing import Any
from urllib.parse import urlparse

from core.plugin_sdk import (
    apply_global_plugin_fallback,
    load_plugin_config,
    load_plugins_global_config,
    resolve_plugin_library_path,
)

from .dedup import VALID_DEDUP_LANGUAGES, VALID_DEDUP_PRIORITIES

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(PLUGIN_DIR, "data", "jmcomic.db")

LOCAL_FAV_HANDLE = "local_favorites"
LOCAL_FAV_DIR_NAME = "本地收藏"
DEFAULT_FAV_FID = "0"
DEFAULT_FAV_DIR_NAME = "默认收藏夹"
MAX_LLM_CUSTOM_PROMPT_LEN = 2000

_ALBUM_URL_RE = re.compile(
    r"(?:https?://)?[A-Za-z0-9.-]+/(?:album|photo)/(\d{1,12})(?:[/?#\s]|$)",
    re.IGNORECASE,
)
_ALBUM_PREFIX_RE = re.compile(r"^(?:jm[-_:\s#]*)?(\d{1,12})$", re.IGNORECASE)
_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)(?!\[REDACTED\])([^\s;,&'\"}\]]+)")
_SECRET_KV_RE = re.compile(
    r"(?i)((?:AVS|password|passwd|pwd|cookie|cookies|jwttoken|jwt_token|authorization|x-api-key|api[-_]?key|token)[\"']?\s*[=:]\s*[\"']?(?:Bearer\s+)?)(?!\[REDACTED\])([^\s;,&'\"}\]]+)"
)
_DOMAIN_PROTO_RE = re.compile(r"^https?://", re.IGNORECASE)


def extract_album_id(raw: str) -> str:
    """从单条文本（纯数字 / JM123456 / 镜像站 /album/123456 链接）提取纯数字 album_id。"""
    text = str(raw or "").strip()
    if not text or text.startswith("#"):
        return ""

    m_url = _ALBUM_URL_RE.search(text)
    if m_url:
        aid = m_url.group(1).lstrip("0") or "0"
        return aid if aid != "0" else ""

    cleaned = text.strip(" \t\r\n,;，；[]()<>\"'")
    m_pref = _ALBUM_PREFIX_RE.match(cleaned)
    if m_pref:
        aid = m_pref.group(1).lstrip("0") or "0"
        return aid if aid != "0" else ""
    return ""


def resolve_album_targets(raw_text: str) -> dict[str, Any]:
    """解析多行/逗号/空白混合输入，返回去重保序的 targets、resolved 与 failed 明细。"""
    text = str(raw_text or "")
    tokens = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", text) if t.strip()]

    targets: list[str] = []
    resolved: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    seen: set[str] = set()

    for tok in tokens:
        if tok.startswith("#"):
            continue
        aid = extract_album_id(tok)
        if aid:
            if aid not in seen:
                seen.add(aid)
                targets.append(aid)
                resolved.append({"raw": tok, "album_id": aid})
        else:
            failed.append(
                {
                    "raw": tok,
                    "reason": "unrecognized",
                    "message": f"未能识别为有效本子 ID 或链接: {tok[:48]}",
                }
            )

    return {"targets": targets, "resolved": resolved, "failed": failed}


def normalize_album_list(items: Any) -> list[str]:
    """清洗并去重保序化本子 ID 列表（兼容字符串与数组输入）。"""
    if isinstance(items, str):
        return resolve_album_targets(items)["targets"]
    if not isinstance(items, list):
        return []

    out: list[str] = []
    seen: set[str] = set()
    for entry in items:
        s = str(entry or "").strip()
        if not s:
            continue
        direct = extract_album_id(s)
        candidates = [direct] if direct else resolve_album_targets(s)["targets"]
        for aid in candidates:
            if aid and aid not in seen:
                seen.add(aid)
                out.append(aid)
    return out


def resolve_author_targets(raw_text: str) -> dict[str, Any]:
    """解析作者目标输入（按换行/中英文逗号/分号拆分，保留作者名内部空格，大小写不敏感去重保序）。"""
    text = str(raw_text or "")
    parts = [p.strip() for p in re.split(r"[\r\n,;，；]+", text) if p.strip()]

    targets: list[str] = []
    resolved: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    seen: set[str] = set()

    for part in parts:
        if part.startswith("#"):
            continue
        cleaned = part.strip(" \t\r\n\"'")
        if not cleaned:
            continue
        if len(cleaned) > 120:
            failed.append(
                {
                    "raw": cleaned[:48],
                    "reason": "too_long",
                    "message": f"作者名过长（超过 120 字符）: {cleaned[:32]}",
                }
            )
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            targets.append(cleaned)
            resolved.append({"raw": part, "author": cleaned})

    return {"targets": targets, "resolved": resolved, "failed": failed}


def normalize_author_list(items: Any) -> list[str]:
    """清洗并去重保序化目标作者列表（兼容字符串与数组输入）。"""
    if isinstance(items, str):
        return resolve_author_targets(items)["targets"]
    if not isinstance(items, list):
        return []

    out: list[str] = []
    seen: set[str] = set()
    for entry in items:
        s = str(entry or "").strip()
        if not s or s.startswith("#"):
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def normalize_domain_list(items: Any) -> list[str]:
    """清洗自定义域名列表：剥离协议头与尾部路径，去重保序。"""
    raw_items: list[str]
    if isinstance(items, str):
        raw_items = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", items) if t.strip()]
    elif isinstance(items, list):
        raw_items = [str(x or "").strip() for x in items if str(x or "").strip()]
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        candidate = item
        if "://" in candidate:
            parsed = urlparse(candidate)
            candidate = (parsed.netloc or parsed.path or "").strip()
        else:
            candidate = _DOMAIN_PROTO_RE.sub("", candidate).split("/", 1)[0].strip()
        candidate = candidate.rstrip("/")
        key = candidate.lower()
        if candidate and key not in seen:
            seen.add(key)
            out.append(candidate)
    return out


def normalize_string_id_list(items: Any) -> list[str]:
    if isinstance(items, str):
        raw = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", items) if t.strip()]
    elif isinstance(items, list):
        raw = [str(x or "").strip() for x in items if str(x or "").strip()]
    else:
        return []

    out: list[str] = []
    seen: set[str] = set()
    for s in raw:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def apply_jmcomic_network_fallback(
    cfg: dict[str, Any],
    *,
    global_cfg: dict[str, Any] | None = None,
    project_root: str | None = None,
) -> dict[str, Any]:
    """将 JMComic 的 `network` 留空项回退至 `plugins_global.network`。"""
    out = copy.deepcopy(cfg) if isinstance(cfg, dict) else {}
    g = global_cfg if isinstance(global_cfg, dict) else load_plugins_global_config(project_root)
    g_net = g.get("network") if isinstance(g.get("network"), dict) else {}

    net = dict(out.get("network") or {}) if isinstance(out.get("network"), dict) else {}

    from core.plugin_sdk import normalize_bool, normalize_optional_bool

    proxy_val = net.get("proxy")
    if proxy_val is None or not str(proxy_val).strip():
        g_proxy = g_net.get("proxy")
        net["proxy"] = str(g_proxy).strip() if (g_proxy is not None and str(g_proxy).strip()) else None
    else:
        net["proxy"] = str(proxy_val).strip()

    use_sys_val = normalize_optional_bool(net.get("use_system_proxy"))
    if use_sys_val is None:
        net["use_system_proxy"] = normalize_bool(g_net.get("use_system_proxy"), True)
    else:
        net["use_system_proxy"] = use_sys_val

    if net.get("connect_timeout") is None:
        net["connect_timeout"] = float(g_net.get("connect_timeout") or 10.0)
    else:
        net["connect_timeout"] = max(2.0, float(net["connect_timeout"]))

    if net.get("read_timeout") is None:
        net["read_timeout"] = float(g_net.get("read_timeout") or 30.0)
    else:
        net["read_timeout"] = max(5.0, float(net["read_timeout"]))

    if net.get("retry_times") is None:
        g_retry = g_net.get("retry_times")
        net["retry_times"] = int(3 if g_retry is None else g_retry)
    else:
        net["retry_times"] = max(0, int(net["retry_times"]))

    net["api_domains"] = normalize_domain_list(net.get("api_domains"))
    net["html_domains"] = normalize_domain_list(net.get("html_domains"))
    out["network"] = net
    return out


def normalize_jmcomic_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """清洗并归一化 JMComic 插件配置，安全裁剪数值区间并保留 llm 空串/null 全局回退语义。"""
    out = copy.deepcopy(cfg) if isinstance(cfg, dict) else {}

    if isinstance(out.get("targets"), dict):
        if "albums" in out["targets"]:
            out["targets"]["albums"] = normalize_album_list(out["targets"]["albums"])
        if "authors" in out["targets"]:
            out["targets"]["authors"] = normalize_author_list(out["targets"]["authors"])

    if isinstance(out.get("crawler"), dict):
        crawler = out["crawler"]
        if "disabled_collects_ids" in crawler:
            crawler["disabled_collects_ids"] = normalize_string_id_list(crawler["disabled_collects_ids"])

        pref_lang = str(crawler.get("author_preferred_language") or "zh").strip().lower()
        crawler["author_preferred_language"] = pref_lang if pref_lang in VALID_DEDUP_LANGUAGES else "zh"

        dedup_prio = str(crawler.get("author_dedup_priority") or "language_first").strip().lower()
        crawler["author_dedup_priority"] = dedup_prio if dedup_prio in VALID_DEDUP_PRIORITIES else "language_first"

        crawler["author_dedup_enabled"] = bool(crawler.get("author_dedup_enabled", True))
        crawler["author_dedup_rule_enabled"] = bool(crawler.get("author_dedup_rule_enabled", True))
        crawler["author_dedup_llm_enabled"] = bool(crawler.get("author_dedup_llm_enabled", False))
        raw_custom_prompt = crawler.get("author_dedup_llm_custom_prompt")
        crawler["author_dedup_llm_custom_prompt"] = (
            str(raw_custom_prompt or "").strip()[:MAX_LLM_CUSTOM_PROMPT_LEN]
        )

        impl = str(crawler.get("client_impl") or "api").strip().lower()
        crawler["client_impl"] = impl if impl in ("api", "html") else "api"

        img_fmt = str(crawler.get("image_format") or "webp").strip().lower()
        crawler["image_format"] = img_fmt if img_fmt in ("webp", "png", "jpg") else "webp"

        try:
            quality = int(crawler.get("webp_quality") if crawler.get("webp_quality") is not None else 95)
        except (TypeError, ValueError):
            quality = 95
        crawler["webp_quality"] = max(60, min(100, quality))

        try:
            img_conc = int(crawler.get("image_concurrency") if crawler.get("image_concurrency") is not None else 4)
        except (TypeError, ValueError):
            img_conc = 4
        crawler["image_concurrency"] = max(1, min(16, img_conc))

        try:
            d_min = max(0.0, float(crawler.get("api_delay_min") if crawler.get("api_delay_min") is not None else 0.6))
        except (TypeError, ValueError):
            d_min = 0.6
        try:
            d_max = max(d_min, float(crawler.get("api_delay_max") if crawler.get("api_delay_max") is not None else 1.5))
        except (TypeError, ValueError):
            d_max = max(d_min, 1.5)
        crawler["api_delay_min"] = round(min(d_min, 10.0), 2)
        crawler["api_delay_max"] = round(min(max(crawler["api_delay_min"], d_max), 15.0), 2)

    if isinstance(out.get("network"), dict):
        net = out["network"]
        if "api_domains" in net:
            net["api_domains"] = normalize_domain_list(net["api_domains"])
        if "html_domains" in net:
            net["html_domains"] = normalize_domain_list(net["html_domains"])
        proxy_raw = net.get("proxy")
        if proxy_raw is not None and not str(proxy_raw).strip():
            net["proxy"] = None
        if "use_system_proxy" in net:
            from core.plugin_sdk import normalize_optional_bool

            net["use_system_proxy"] = normalize_optional_bool(net.get("use_system_proxy"))

    if isinstance(out.get("llm"), dict):
        llm = out["llm"]
        llm["api_base"] = str(llm.get("api_base") or "").strip().rstrip("/")
        llm["api_key"] = str(llm.get("api_key") or "").strip()
        llm["model"] = str(llm.get("model") or "").strip()
        raw_timeout = llm.get("timeout_sec")
        if raw_timeout is None or isinstance(raw_timeout, bool) or (
            isinstance(raw_timeout, str) and not raw_timeout.strip()
        ):
            llm["timeout_sec"] = None
        else:
            try:
                t_val = int(round(float(raw_timeout)))
                llm["timeout_sec"] = max(10, min(180, t_val))
            except (TypeError, ValueError):
                llm["timeout_sec"] = None
        raw_effort = str(llm.get("reasoning_effort") or "").strip().lower()
        if "proxy" in llm:
            lp_raw = llm.get("proxy")
            if lp_raw is not None and not str(lp_raw).strip():
                llm["proxy"] = None
        if "use_system_proxy" in llm:
            from core.plugin_sdk import normalize_optional_bool

            llm["use_system_proxy"] = normalize_optional_bool(llm.get("use_system_proxy"))
        llm["reasoning_effort"] = (
            raw_effort if raw_effort in ("off", "low", "medium", "high", "max") else ""
        )

    if isinstance(out.get("auth"), dict):
        auth = out["auth"]
        username = str(auth.get("username") or "").strip()
        password = str(auth.get("password") or "").strip()
        cookies = str(auth.get("cookies") or "").strip()
        auth["username"] = username

        cur_status = str(auth.get("account_status") or "").strip()
        if not ((username and password) or cookies):
            auth["account_status"] = "未配置账号"
            auth["account_name"] = ""
        elif not cur_status or cur_status == "未配置账号":
            auth["account_status"] = (
                f"已配置账号 {username}（待验证）" if (username and password) else "已配置 Cookie（待验证）"
            )

    return out


def load_jmcomic_config(
    plugin_dir: str = PLUGIN_DIR,
    *,
    resolve_global: bool = True,
    project_root: str | None = None,
) -> dict[str, Any]:
    """加载 JMComic 插件配置，按需回退全局 llm/network 配置并执行归一化。"""
    cfg = load_plugin_config(
        plugin_dir,
        resolve_global=resolve_global,
        project_root=project_root,
    )
    cfg = normalize_jmcomic_config(cfg)
    if resolve_global:
        llm_sec = cfg.get("llm")
        if isinstance(llm_sec, dict) and (
            llm_sec.get("timeout_sec") is None
            or not str(llm_sec.get("api_base") or "").strip()
            or not str(llm_sec.get("model") or "").strip()
            or not str(llm_sec.get("reasoning_effort") or "").strip()
        ):
            cfg = apply_global_plugin_fallback(cfg, project_root=project_root)
            cfg = normalize_jmcomic_config(cfg)
        cfg = apply_jmcomic_network_fallback(cfg, project_root=project_root)
    return cfg


def resolve_jmcomic_library_path(
    cfg: dict[str, Any] | None = None,
    *,
    plugin_dir: str = PLUGIN_DIR,
    project_root: str | None = None,
) -> str:
    return resolve_plugin_library_path(
        plugin_dir,
        cfg,
        project_root=project_root,
    )


def redact_secrets(text: Any, cfg: dict[str, Any] | None = None) -> str:
    """脱敏日志或异常字符串中的密码、Cookie、AVS、Bearer 与 LLM API Key 明文。"""
    out = str(text or "")
    if not out:
        return ""

    if isinstance(cfg, dict):
        auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
        for key in ("password", "cookies"):
            secret = str(auth.get(key) or "").strip()
            if secret and len(secret) >= 3:
                out = out.replace(secret, "[REDACTED]")
                for part in re.split(r"[;\r\n]+", secret):
                    p = part.strip()
                    if "=" in p:
                        val = p.split("=", 1)[1].strip()
                        if val and len(val) >= 4:
                            out = out.replace(val, "[REDACTED]")

        llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
        api_key = str(llm.get("api_key") or "").strip()
        if api_key and len(api_key) >= 3:
            out = out.replace(api_key, "[REDACTED]")

    out = _SECRET_KV_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    return out


def atomic_update_plugin_config(
    plugin_dir: str,
    patch: dict[str, Any],
    *,
    config_file: str = "config.json",
) -> None:
    """原子局部合并写入插件 config.json（先写 .tmp 再 os.replace）。"""
    cfg_path = os.path.join(plugin_dir, config_file)
    current: dict[str, Any] = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                current = loaded
        except Exception:
            current = {}

    def _merge(dst: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
        merged = dict(dst)
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k] = _merge(merged[k], v)
            else:
                merged[k] = v
        return merged

    updated = _merge(current, patch)
    os.makedirs(os.path.dirname(os.path.abspath(cfg_path)), exist_ok=True)
    tmp_path = f"{cfg_path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(updated, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cfg_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def atomic_remove_album_target(
    plugin_dir: str,
    album_id: str,
    *,
    config_file: str = "config.json",
) -> bool:
    """从磁盘最新 config.json 的 `targets.albums` 精准原子移除单个已完成的 album_id。

    读取最新磁盘配置后再做精准剔除，避免覆盖爬虫运行期间用户新添加的待爬取项。
    返回 True 表示配置确实发生变化并已落盘。
    """
    target_aid = extract_album_id(str(album_id or ""))
    if not target_aid:
        return False

    cfg_path = os.path.join(plugin_dir, config_file)
    if not os.path.isfile(cfg_path):
        return False

    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            current = json.load(f)
    except Exception:
        return False
    if not isinstance(current, dict):
        return False

    targets = current.get("targets")
    if not isinstance(targets, dict):
        return False
    raw_albums = targets.get("albums")
    if not isinstance(raw_albums, list) or not raw_albums:
        return False

    kept: list[str] = []
    removed = False
    for entry in raw_albums:
        s = str(entry or "").strip()
        if not s:
            continue
        aid = extract_album_id(s)
        if aid == target_aid:
            removed = True
            continue
        kept.append(s)

    if not removed:
        return False

    updated = copy.deepcopy(current)
    updated.setdefault("targets", {})["albums"] = kept

    tmp_path = f"{cfg_path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(updated, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cfg_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return True


def inspect_jmcomic_folder_config_link(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else {}
    handle = str(creator_info.get("handle") or "").strip()
    low = handle.lower()
    folder_rel = str(creator_info.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    group_type = str(creator_info.get("group_type") or "").strip().lower()
    if low == LOCAL_FAV_HANDLE or folder_rel == LOCAL_FAV_DIR_NAME:
        return {"in_target_list": False, "summary": "", "kind": "local_favorites"}
    if group_type == "author":
        targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
        keys = {str(creator_info.get(k) or "").strip().lower() for k in ("handle", "display_name", "external_id") if str(creator_info.get(k) or "").strip()}
        for entry in (targets.get("authors") or []):
            s = str(entry or "").strip()
            if s and s.lower() in keys:
                return {"in_target_list": True, "summary": f"作者监控列表 ({creator_info.get('display_name') or handle})", "kind": "author"}
        return {"in_target_list": False, "summary": "", "kind": "none"}
    if low.startswith("fav_"):
        fid = handle[4:].strip()
        crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
        disabled = {str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()}
        active = bool(fid and fid not in disabled)
        return {"in_target_list": active, "summary": f"收藏夹同步 ({creator_info.get('display_name') or fid})" if active else "", "kind": "collect" if active else "none"}
    return {"in_target_list": False, "summary": "", "kind": "none"}


def unlink_jmcomic_folder_from_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cfg = config if isinstance(config, dict) else {}
    handle = str(creator_info.get("handle") or "").strip()
    low = handle.lower()
    folder_rel = str(creator_info.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    group_type = str(creator_info.get("group_type") or "").strip().lower()
    if low == LOCAL_FAV_HANDLE or folder_rel == LOCAL_FAV_DIR_NAME:
        return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
    if group_type == "author":
        targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
        keys = {str(creator_info.get(k) or "").strip().lower() for k in ("handle", "display_name", "external_id") if str(creator_info.get(k) or "").strip()}
        kept: list[str] = []
        removed: list[str] = []
        for entry in (targets.get("authors") or []):
            s = str(entry or "").strip()
            if not s:
                continue
            if s.lower() in keys:
                removed.append(s)
            else:
                kept.append(s)
        if not removed:
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        return {
            "changed": True,
            "config_patch": {"targets": {"authors": kept}},
            "restore_payload": {"kind": "author", "removed_entries": removed},
            "summary": f"已从作者监控列表移除 {creator_info.get('display_name') or handle}",
        }
    if low.startswith("fav_"):
        fid = handle[4:].strip()
        if not fid:
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
        disabled = [str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()]
        if fid in disabled:
            return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
        disabled.append(fid)
        return {
            "changed": True,
            "config_patch": {"crawler": {"disabled_collects_ids": disabled}},
            "restore_payload": {"kind": "collect", "collect_id": fid, "label": str(creator_info.get("display_name") or "")},
            "summary": f"已取消勾选收藏夹「{creator_info.get('display_name') or fid}」同步",
        }
    return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}


def relink_jmcomic_folder_to_config(restore_payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    rp = restore_payload if isinstance(restore_payload, dict) else {}
    cfg = config if isinstance(config, dict) else {}
    kind = str(rp.get("kind") or "").strip().lower()
    if kind == "collect" or rp.get("collect_id"):
        fid = str(rp.get("collect_id") or "").strip()
        crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
        disabled = [str(x).strip() for x in (crawler.get("disabled_collects_ids") or []) if str(x).strip()]
        if not fid or fid not in disabled:
            return {"changed": False, "config_patch": {}, "summary": ""}
        return {"changed": True, "config_patch": {"crawler": {"disabled_collects_ids": [x for x in disabled if x != fid]}}, "summary": f"已重新勾选收藏夹「{rp.get('label') or fid}」同步"}
    entries = [str(x).strip() for x in (rp.get("removed_entries") or []) if str(x).strip()]
    if entries:
        targets = cfg.get("targets") if isinstance(cfg.get("targets"), dict) else {}
        cur = [str(x).strip() for x in (targets.get("authors") or []) if str(x).strip()]
        existing = {x.lower() for x in cur}
        added = [e for e in entries if e.lower() not in existing and not existing.add(e.lower())]
        if added:
            cur.extend(added)
            return {"changed": True, "config_patch": {"targets": {"authors": cur}}, "summary": f"已重新加入作者监控列表 ({len(added)} 项)"}
    return {"changed": False, "config_patch": {}, "summary": ""}
