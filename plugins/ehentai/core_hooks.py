"""EHentai 插件核心协议 Hook (plugins/ehentai/core_hooks.py)。

父进程通过 `plugins.ehentai.core_hooks` 惰性加载，子进程通过 `import core_hooks` 复用 Cookie 校验；
严禁在此模块中修改 `sys.path`。
"""

from __future__ import annotations

import re
import time
from typing import Any

import httpx

from core.cookie_sync.cdp import parse_cookie_string
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext
from core.plugin_sdk import sanitize_filename

_EH_GALLERY_URL_RE = re.compile(r"https?://(?:exhentai|e-hentai)\.org/g/(\d+)/([0-9a-fA-F]+)/?")
_EH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def normalize_favcat_list(items: Any) -> list[int]:
    if isinstance(items, str):
        raw_items = [t.strip() for t in re.split(r"[\r\n,;，；\s]+", items) if t.strip()]
    elif isinstance(items, list):
        raw_items = items
    else:
        return list(range(10))

    out: list[int] = []
    seen: set[int] = set()
    for it in raw_items:
        try:
            val = int(it)
        except (TypeError, ValueError):
            continue
        if 0 <= val <= 9 and val not in seen:
            seen.add(val)
            out.append(val)
    return sorted(out)


def inspect_ehentai_cookies(cookie_str: str) -> dict[str, Any]:
    parsed = parse_cookie_string(cookie_str)
    member_id = parsed.get("ipb_member_id", "").strip()
    pass_hash = parsed.get("ipb_pass_hash", "").strip()
    igneous = parsed.get("igneous", "").strip()
    logged_in = bool(member_id and pass_hash)
    has_exhentai = bool(logged_in and igneous and igneous.lower() != "mystery")
    return {
        "logged_in": logged_in,
        "member_id": member_id,
        "has_ipb_pass_hash": bool(pass_hash),
        "has_exhentai": has_exhentai,
        "cookie_count": len(parsed),
    }


def inspect_cookies(cookie_str: str) -> dict[str, Any]:
    return inspect_ehentai_cookies(cookie_str)


def format_cookie_status(meta: dict[str, Any]) -> str:
    if meta.get("logged_in"):
        ex_part = " · 里站可用" if meta.get("has_exhentai") else " · 仅表站 (无有效 igneous)"
        return f"已登录 Member #{meta.get('member_id', '')}{ex_part}"
    return "未检测到有效 ipb_member_id / ipb_pass_hash 登录态"


async def verify_cookies_online(
    cookie_str: str,
    proxy: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info = dict(meta) if isinstance(meta, dict) else inspect_ehentai_cookies(cookie_str)
    info["status_text"] = format_cookie_status(info)
    return info


def apply_synced_cookies(cfg: dict[str, Any], cookie_str: str, meta: dict[str, Any]) -> dict[str, Any]:
    status_text = str(meta.get("status_text") or format_cookie_status(meta))
    return {
        "auth": {
            "cookies": cookie_str,
            "cookie_updated_at": int(time.time()),
            "account_status": status_text,
            "member_id": str(meta.get("member_id") or ""),
            "has_exhentai": bool(meta.get("has_exhentai")),
        }
    }


_VALID_IMAGE_QUALITIES = ("orig", "resample")


def normalize_config(merged: dict[str, Any], default_cfg: dict[str, Any]) -> dict[str, Any]:
    if isinstance(merged.get("crawler"), dict):
        crawler = merged["crawler"]
        if "favcats" in crawler:
            crawler["favcats"] = normalize_favcat_list(crawler["favcats"])
        if "use_gp_archive" in crawler:
            crawler["use_gp_archive"] = bool(crawler["use_gp_archive"])
        if "image_quality" in crawler:
            raw_q = str(crawler.get("image_quality") or "orig").strip().lower()
            crawler["image_quality"] = raw_q if raw_q in _VALID_IMAGE_QUALITIES else "orig"
        if "allow_quality_downgrade" in crawler:
            crawler["allow_quality_downgrade"] = bool(crawler["allow_quality_downgrade"])

    if isinstance(merged.get("auth"), dict) and "cookies" in merged["auth"]:
        cookie_val = str(merged["auth"].get("cookies") or "").strip()
        info = inspect_ehentai_cookies(cookie_val)
        merged["auth"]["member_id"] = info["member_id"]
        merged["auth"]["has_exhentai"] = info["has_exhentai"]
        merged["auth"]["account_status"] = (
            f"Member #{info['member_id']}" + (" (含里站)" if info["has_exhentai"] else "")
            if info["logged_in"]
            else "未登录"
        )
    return merged


def resolve_folder_role(creator_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, bool]:
    """EHentai 全部 favcat 收藏夹均视为在线收藏文件夹。"""
    del config
    handle = str(creator_detail.get("handle") or "").strip().lower()
    group_type = str(creator_detail.get("group_type") or "").strip().lower()
    raw_favcat = creator_detail.get("favcat")
    try:
        favcat = int(raw_favcat) if raw_favcat is not None and str(raw_favcat).strip() != "" else -1
    except (TypeError, ValueError):
        favcat = -1
    is_likes = bool(favcat >= 0 or handle.startswith("favcat_") or group_type == "favorites")
    return {"is_likes_folder": is_likes}


def _format_eh_favcat_dir(favcat: int, favcat_name: str) -> str:
    safe = sanitize_filename(favcat_name or f"Favorites {favcat}", fallback=f"Favorites_{favcat}", max_len=48)
    return f"{favcat}_{safe}"


def list_favorite_folders(
    config: dict[str, Any],
    db_creators: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """返回 EHentai 全部 0~9 收藏夹分组（优先沿用本地库已有自定义名称与目录）。"""
    del config
    by_cat: dict[int, dict[str, Any]] = {}
    for c in db_creators or []:
        try:
            cat = int(c.get("favcat")) if c.get("favcat") is not None else -1
        except (TypeError, ValueError):
            cat = -1
        if 0 <= cat <= 9:
            by_cat[cat] = c

    out: list[dict[str, Any]] = []
    for cat in range(10):
        existing = by_cat.get(cat)
        name = (
            str(existing.get("favcat_name") or existing.get("display_name") or "").strip()
            if existing
            else ""
        ) or f"Favorites {cat}"
        folder_rel = (
            str(existing.get("folder_rel_path") or "").replace("\\", "/").strip("/")
            if existing
            else ""
        ) or _format_eh_favcat_dir(cat, name)
        out.append(
            {
                "folder_id": str(cat),
                "name": name,
                "handle": f"favcat_{cat}",
                "folder_rel_path": folder_rel,
                "external_id": str(cat),
                "group_name": name,
                "group_type": "favorites",
                "favcat": cat,
                "favcat_name": name,
                "creator_id": int(existing["id"]) if existing and existing.get("id") else None,
                "can_be_target": True,
                "work_count": int(existing.get("work_count") or 0) if existing else 0,
            }
        )
    return out


def _extract_gid_token(work_detail: dict[str, Any]) -> tuple[str, str]:
    src_url = str(work_detail.get("source_url") or "").strip()
    m = _EH_GALLERY_URL_RE.search(src_url)
    if m:
        return m.group(1), m.group(2)
    gid = str(work_detail.get("work_id") or "").strip()
    extra = work_detail.get("extra_metadata") if isinstance(work_detail.get("extra_metadata"), dict) else {}
    token = str(extra.get("token") or extra.get("gallery_token") or "").strip()
    return gid, token


def _resolve_eh_base_url(work_detail: dict[str, Any], config: dict[str, Any], has_exhentai: bool) -> str:
    src_url = str(work_detail.get("source_url") or "").lower()
    use_ex = bool((config.get("crawler") or {}).get("use_exhentai", False))
    if (use_ex or "exhentai.org" in src_url) and has_exhentai:
        return "https://exhentai.org"
    return "https://e-hentai.org"


async def _post_ehentai_fav_action(
    work_detail: dict[str, Any],
    config: dict[str, Any],
    *,
    favcat_value: str,
    favnote: str = "",
    client_factory: Any = None,
) -> dict[str, Any]:
    gid, token = _extract_gid_token(work_detail)
    if not gid or not gid.isdigit() or not token:
        raise OnlineActionError("缺少图集 GID 或 Token，无法执行 EHentai 在线收藏操作")

    auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
    cookie_str = str(auth.get("cookies") or "").strip()
    info = inspect_ehentai_cookies(cookie_str)
    if not info["logged_in"]:
        raise OnlineActionError("未配置有效的 EHentai 登录 Cookies，无法执行在线操作")

    from core.plugin_sdk import build_httpx_proxy_kwargs, resolve_plugin_proxy_settings

    base_url = _resolve_eh_base_url(work_detail, config, bool(info["has_exhentai"]))
    popup_url = f"{base_url}/gallerypopups.php?gid={gid}&t={token}&act=addfav"
    proxy, use_system_proxy = resolve_plugin_proxy_settings(config)

    headers = {
        "User-Agent": _EH_UA,
        "Cookie": cookie_str,
        "Referer": popup_url,
        "Origin": base_url,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    form_data = {
        "favcat": str(favcat_value),
        "favnote": str(favnote or ""),
        "apply": "Apply Changes",
        "update": "1",
    }

    client_kwargs: dict[str, Any] = {
        "timeout": 20.0,
        "follow_redirects": True,
        **build_httpx_proxy_kwargs(proxy, use_system_proxy),
    }

    try:
        if client_factory is not None:
            async with client_factory(client_kwargs) as client:
                resp = await client.post(popup_url, data=form_data, headers=headers)
        else:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(popup_url, data=form_data, headers=headers)
    except httpx.TimeoutException as exc:
        raise OnlineActionError("连接 EHentai 超时，请检查网络或代理设置") from exc
    except Exception as exc:
        raise OnlineActionError(f"请求 EHentai 失败: {type(exc).__name__}") from exc

    if resp.status_code == 429:
        raise OnlineActionError("EHentai 触发频率限制 (429)，请稍后再试")
    if resp.status_code in (401, 403):
        raise OnlineActionError("EHentai 登录态已失效或无权访问，请重新更新 Cookies")
    if resp.status_code != 200:
        raise OnlineActionError(f"EHentai 在线操作失败 (HTTP {resp.status_code})")

    text_low = (resp.text or "").lower()
    if "you must be logged in" in text_low or "ip address has been temporarily banned" in text_low:
        raise OnlineActionError("EHentai 登录态失效或 IP 受限，请检查 Cookies 与网络")
    if "invalid gallery" in text_low or "key missing" in text_low:
        raise OnlineActionError("EHentai 图集链接或 Token 无效")

    return {"gid": gid, "base_url": base_url}


async def unfavorite_work(
    work_detail: dict[str, Any],
    config: dict[str, Any],
    ctx: UnfavoriteContext,
    *,
    client_factory: Any = None,
) -> dict[str, Any]:
    """在线取消 EHentai 图集收藏（favcat=favdel）。"""
    del ctx
    res = await _post_ehentai_fav_action(
        work_detail,
        config,
        favcat_value="favdel",
        client_factory=client_factory,
    )
    return {
        "ok": True,
        "source": "ehentai",
        "work_id": res["gid"],
        "mode": "instant",
        "queued": False,
        "results": {"favorite": "removed"},
        "message": f"已取消 EHentai 在线收藏 (#{res['gid']})",
    }


async def move_favorite_work(
    work_detail: dict[str, Any],
    target_folder: dict[str, Any],
    config: dict[str, Any],
    ctx: MoveFavoriteContext,
    *,
    client_factory: Any = None,
) -> dict[str, Any]:
    """在线将 EHentai 图集移动至目标 favcat (0..9) 收藏夹。"""
    del ctx
    raw_cat = target_folder.get("favcat")
    if raw_cat is None or int(raw_cat) < 0:
        raw_cat = target_folder.get("folder_id")
    try:
        cat = int(raw_cat)
    except (TypeError, ValueError) as exc:
        raise OnlineActionError(f"无效的 EHentai 目标收藏夹编号: {raw_cat}") from exc
    if not (0 <= cat <= 9):
        raise OnlineActionError(f"EHentai 目标收藏夹编号超出范围 (0~9): {cat}")

    target_name = str(target_folder.get("name") or f"Favorites {cat}").strip() or f"Favorites {cat}"
    res = await _post_ehentai_fav_action(
        work_detail,
        config,
        favcat_value=str(cat),
        client_factory=client_factory,
    )
    return {
        "ok": True,
        "source": "ehentai",
        "work_id": res["gid"],
        "mode": "instant",
        "queued": False,
        "message": f"已将图集移动至「{target_name}」",
        "extra_metadata_patch": {
            "favcat": cat,
            "favcat_name": target_name,
        },
    }


def inspect_crawl_readiness(
    config: dict[str, Any],
    *,
    cdp_connected: bool = False,
    chrome_probed: bool = False,
    target_kind: str = "",
) -> dict[str, Any]:
    del cdp_connected, chrome_probed, target_kind
    cookie_str = str(((config or {}).get("auth") or {}).get("cookies") or "").strip()
    info = inspect_cookies(cookie_str) if cookie_str else {}
    if info.get("logged_in"):
        return {
            "ready": True,
            "auth_kind": "cookies",
            "reason": "已配置 EHentai Cookies",
        }
    return {
        "ready": False,
        "auth_kind": "none",
        "reason": "请先配置或同步 EHentai Cookies",
    }


def resolve_single_crawl_target(
    config: dict[str, Any],
    target_ref: dict[str, Any],
    *,
    creator_row: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    del config
    ref_kind = str(target_ref.get("kind") or "").strip().lower()
    raw = str(target_ref.get("value") if target_ref.get("value") is not None else "").strip()

    # 1. 优先从 creator_row / collection 提取 favcat (0..9)
    cat: int | None = None
    if isinstance(creator_row, dict):
        row_cat = creator_row.get("favcat")
        if row_cat is not None and str(row_cat).strip().lstrip("-").isdigit():
            c_int = int(row_cat)
            if 0 <= c_int <= 9:
                cat = c_int
        if cat is None:
            row_handle = str(creator_row.get("handle") or "").strip()
            m_row = re.fullmatch(r"favcat_([0-9])", row_handle, re.I)
            if m_row:
                cat = int(m_row.group(1))

    if cat is None and raw:
        m_fav = re.fullmatch(r"(?:favcat_)?([0-9])", raw, re.I)
        if m_fav and (ref_kind in ("collection", "creator", "config_target", "") or raw.lower().startswith("favcat_")):
            cat = int(m_fav.group(1))

    if cat is not None:
        token = f"favcat_{cat}"
        label = (
            str(target_ref.get("label") or "").strip()
            or (
                str(creator_row.get("display_name") or creator_row.get("favcat_name") or "").strip()
                if isinstance(creator_row, dict)
                else ""
            )
            or f"Favorites {cat}"
        )
        return {
            "cli_token": token,
            "dedup_key": f"collection:{token}",
            "display_label": label,
            "target_kind": "collection",
        }

    # 2. 兼容单图集 URL / gid/token / gid
    if raw:
        m_url = re.search(r"/g/(\d+)/([0-9a-fA-F]+)", raw)
        if m_url:
            gid = m_url.group(1)
            return {
                "cli_token": raw,
                "dedup_key": f"work:{gid}",
                "display_label": str(target_ref.get("label") or f"图集 #{gid}").strip(),
                "target_kind": "work",
            }
        m_pair = re.fullmatch(r"(\d+)/([0-9a-fA-F]+)", raw)
        if m_pair:
            gid = m_pair.group(1)
            return {
                "cli_token": raw,
                "dedup_key": f"work:{gid}",
                "display_label": str(target_ref.get("label") or f"图集 #{gid}").strip(),
                "target_kind": "work",
            }
        if raw.isdigit():
            return {
                "cli_token": raw,
                "dedup_key": f"work:{raw}",
                "display_label": str(target_ref.get("label") or f"图集 #{raw}").strip(),
                "target_kind": "work",
            }
    return None


def _extract_eh_favcat(creator_info: dict[str, Any]) -> int | None:
    raw = creator_info.get("favcat")
    if raw is not None and str(raw).strip().lstrip("-").isdigit():
        c = int(raw)
        if 0 <= c <= 9:
            return c
    m = re.fullmatch(r"favcat_([0-9])", str(creator_info.get("handle") or "").strip(), re.I)
    return int(m.group(1)) if m else None


def inspect_folder_config_link(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cat = _extract_eh_favcat(creator_info)
    crawler = (config or {}).get("crawler") if isinstance(config, dict) else {}
    raw_favs = (crawler or {}).get("favcats")
    favcats = sorted({int(x) for x in raw_favs if str(x).strip().isdigit()}) if isinstance(raw_favs, list) else list(range(10))
    if cat is not None and cat in favcats:
        label = str(creator_info.get("display_name") or creator_info.get("favcat_name") or f"Favorites {cat}")
        return {"in_target_list": True, "summary": f"收藏夹同步 ({label})", "kind": "favcat"}
    return {"in_target_list": False, "summary": "", "kind": "none"}


def unlink_folder_from_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    cat = _extract_eh_favcat(creator_info)
    crawler = (config or {}).get("crawler") if isinstance(config, dict) else {}
    raw_favs = (crawler or {}).get("favcats")
    favcats = sorted({int(x) for x in raw_favs if str(x).strip().isdigit()}) if isinstance(raw_favs, list) else list(range(10))
    if cat is None or cat not in favcats:
        return {"changed": False, "config_patch": {}, "restore_payload": {}, "summary": ""}
    new_favs = [x for x in favcats if x != cat]
    label = str(creator_info.get("display_name") or creator_info.get("favcat_name") or f"Favorites {cat}")
    return {
        "changed": True,
        "config_patch": {"crawler": {"favcats": new_favs}},
        "restore_payload": {"kind": "favcat", "favcat": cat, "label": label},
        "summary": f"已取消勾选收藏夹「{label}」同步",
    }


def relink_folder_to_config(restore_payload: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    rp = restore_payload if isinstance(restore_payload, dict) else {}
    raw_cat = rp.get("favcat")
    if raw_cat is None or not str(raw_cat).strip().isdigit():
        return {"changed": False, "config_patch": {}, "summary": ""}
    cat = int(raw_cat)
    if not (0 <= cat <= 9):
        return {"changed": False, "config_patch": {}, "summary": ""}
    crawler = (config or {}).get("crawler") if isinstance(config, dict) else {}
    raw_favs = (crawler or {}).get("favcats")
    favcats = sorted({int(x) for x in raw_favs if str(x).strip().isdigit()}) if isinstance(raw_favs, list) else []
    if cat in favcats:
        return {"changed": False, "config_patch": {}, "summary": ""}
    new_favs = sorted({*favcats, cat})
    label = str(rp.get("label") or f"Favorites {cat}")
    return {
        "changed": True,
        "config_patch": {"crawler": {"favcats": new_favs}},
        "summary": f"已重新勾选收藏夹「{label}」同步",
    }


def link_folder_to_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """将现存 EHentai 收藏夹分组 (0~9) 幂等加入 favcats 同步列表。"""
    cfg = config if isinstance(config, dict) else {}
    cat = _extract_eh_favcat(creator_info)
    if cat is None or not (0 <= cat <= 9):
        return {
            "ok": False,
            "changed": False,
            "already_linked": False,
            "config_patch": {},
            "summary": "",
            "reason": "EHentai 仅支持关联 0~9 收藏夹分组，当前目录无法识别有效 favcat",
        }
    crawler = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
    raw_favs = crawler.get("favcats")
    favcats = sorted({int(x) for x in raw_favs if str(x).strip().isdigit()}) if isinstance(raw_favs, list) else list(range(10))
    label = str(creator_info.get("display_name") or creator_info.get("favcat_name") or f"Favorites {cat}")
    if cat in favcats:
        return {
            "ok": True,
            "changed": False,
            "already_linked": True,
            "config_patch": {},
            "summary": f"收藏夹「{label}」已在同步列表中",
        }
    relinked = relink_folder_to_config({"kind": "favcat", "favcat": cat, "label": label}, cfg)
    return {
        "ok": True,
        "changed": bool(relinked.get("changed")),
        "already_linked": not bool(relinked.get("changed")),
        "config_patch": relinked.get("config_patch") or {},
        "summary": f"已加入收藏夹「{label}」同步",
    }
