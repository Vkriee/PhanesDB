"""JMComic 插件核心协议 Hook (plugins/jmcomic/core_hooks.py)。

父进程通过 `plugins.jmcomic.core_hooks` 惰性加载，子进程通过同包相对导入复用；
严禁在此模块中修改 `sys.path`。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any, Callable

from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext

from .client_adapter import JmAuthError, JmClientAdapter, JmClientError
from .fav_sync import scan_disk_album_index
from .config import (
    DEFAULT_FAV_FID,
    LOCAL_FAV_DIR_NAME,
    LOCAL_FAV_HANDLE,
    apply_jmcomic_network_fallback,
    extract_album_id,
    inspect_jmcomic_folder_config_link as inspect_folder_config_link,
    normalize_jmcomic_config,
    redact_secrets,
    relink_jmcomic_folder_to_config as relink_folder_to_config,
    resolve_album_targets,
    resolve_author_targets,
    unlink_jmcomic_folder_from_config as unlink_folder_from_config,
)
from .dedup import DedupPolicy, deduplicate_author_albums, enrich_missing_tags_for_dedup, extract_item_signal_tags
from .llm_dedup import LlmDedupError, run_author_dedup_pipeline, save_llm_dedup_cache_snapshot


def normalize_config(merged: dict[str, Any], default_cfg: dict[str, Any]) -> dict[str, Any]:
    """清洗并去重 JMComic 私有配置项，安全裁剪数值区间并更新脱敏账号状态。"""
    del default_cfg
    return normalize_jmcomic_config(merged)


async def resolve_targets(raw_text: str, config: dict[str, Any], list_key: str = "") -> dict[str, Any]:
    """按 list_key 分流解析：targets.authors 解析作者名；targets.albums（或缺省）解析本子车牌号/链接。"""
    del config
    clean_key = str(list_key or "").strip()
    if clean_key == "targets.authors":
        return resolve_author_targets(raw_text)
    return resolve_album_targets(raw_text)


def resolve_folder_role(creator_detail: dict[str, Any], config: dict[str, Any]) -> dict[str, bool]:
    """标识账号收藏夹支持在线取消收藏与移动；本地收藏支持移入在线收藏夹；作者目录仅支持本地删除/拉黑。"""
    del config
    handle = str(creator_detail.get("handle") or "").strip().lower()
    folder_rel = str(creator_detail.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    group_type = str(creator_detail.get("group_type") or "").strip().lower()

    if group_type == "author":
        return {"is_likes_folder": False, "can_move_favorite": False}

    if handle == LOCAL_FAV_HANDLE or folder_rel == LOCAL_FAV_DIR_NAME:
        return {"is_likes_folder": False, "can_move_favorite": True}

    is_online_fav = bool(handle.startswith("fav_") or group_type == "favorites")
    return {"is_likes_folder": is_online_fav, "can_move_favorite": is_online_fav}


def link_folder_to_config(creator_info: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """将现存 JMComic 作者或在线收藏夹幂等加入同步配置（本地收藏夹拒绝关联）。"""
    cfg = config if isinstance(config, dict) else {}
    handle = str(creator_info.get("handle") or "").strip()
    low = handle.lower()
    folder_rel = str(creator_info.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    label = str(creator_info.get("display_name") or handle).strip()
    if low == LOCAL_FAV_HANDLE or folder_rel == LOCAL_FAV_DIR_NAME:
        return {"ok": False, "changed": False, "already_linked": False, "config_patch": {}, "summary": "", "reason": "本地收藏夹不支持加入长期同步目标"}
    linked = inspect_folder_config_link(creator_info, cfg)
    if linked.get("in_target_list"):
        return {"ok": True, "changed": False, "already_linked": True, "config_patch": {}, "summary": f"已在同步配置中 ({label})"}
    if low.startswith("fav_"):
        fid = handle[4:].strip()
        if not fid:
            return {"ok": False, "changed": False, "already_linked": False, "config_patch": {}, "summary": "", "reason": "缺少有效的收藏夹 ID，无法加入同步"}
        relinked = relink_folder_to_config({"kind": "collect", "collect_id": fid, "label": label}, cfg)
        return {"ok": True, "changed": bool(relinked.get("changed")), "already_linked": not bool(relinked.get("changed")), "config_patch": relinked.get("config_patch") or {}, "summary": f"已开启收藏夹「{label or fid}」同步"}
    author_tok = str(creator_info.get("display_name") or creator_info.get("handle") or creator_info.get("external_id") or "").strip()
    if not author_tok:
        return {"ok": False, "changed": False, "already_linked": False, "config_patch": {}, "summary": "", "reason": "缺少有效的作者标识，无法加入作者监控列表"}
    relinked = relink_folder_to_config({"kind": "author", "removed_entries": [author_tok]}, cfg)
    return {"ok": True, "changed": bool(relinked.get("changed")), "already_linked": not bool(relinked.get("changed")), "config_patch": relinked.get("config_patch") or {}, "summary": f"已加入作者监控列表 ({author_tok})"}


async def sync_collects(
    config: dict[str, Any],
    plugin_dir: Path,
    *,
    timeout: float = 35.0,
    chrome_profile: str = "",
    client_factory: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """登录 JMComic 账号并拉取全部收藏夹分组，回写 known_collects 与脱敏登录状态。"""
    del plugin_dir, chrome_profile

    adapter = JmClientAdapter(config, client_factory=client_factory, max_app_retries=1)
    if not adapter.has_credentials():
        raise ValueError("请先在「核心配置」中填写 JMComic 账号密码或有效 AVS Cookie")

    try:
        collects = await asyncio.wait_for(
            adapter.list_favorite_folders(fetch_custom_totals=True),
            timeout=max(5.0, float(timeout or 35.0)),
        )
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"同步 JMComic 收藏夹超时 ({timeout:.0f}s)") from exc
    except JmAuthError as exc:
        raise RuntimeError(redact_secrets(str(exc), config)) from exc
    except JmClientError as exc:
        raise RuntimeError(redact_secrets(str(exc), config)) from exc
    except Exception as exc:
        raise RuntimeError(f"同步 JMComic 收藏夹失败: {redact_secrets(str(exc), config)}") from exc

    account_name = adapter.account_name or str((config.get("auth") or {}).get("username") or "").strip()
    account_status = f"已登录 {account_name}" if account_name else "已登录"
    status_text = (
        f"已获取 {len(collects)} 个收藏夹分组"
        if collects
        else "未发现收藏夹分组"
    )
    return {
        "collects": collects,
        "status_text": status_text,
        "config_patch": {
            "crawler": {"known_collects": collects},
            "auth": {
                "account_status": account_status,
                "account_name": account_name,
            },
        },
    }


async def unfavorite_work(
    work_detail: dict[str, Any],
    config: dict[str, Any],
    ctx: UnfavoriteContext,
    *,
    client_factory: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """调用 JMComic 在线接口取消单部本子收藏，异常统一映射为脱敏后的 OnlineActionError。"""
    del ctx

    raw_wid = str(work_detail.get("work_id") or "").strip()
    album_id = extract_album_id(raw_wid)
    if not album_id or not album_id.isdigit():
        raise OnlineActionError(f"无效的 JMComic 本子 ID: {raw_wid}")

    creator_handle = str(
        work_detail.get("creator_handle")
        or (work_detail.get("creator") or {}).get("handle")
        or ""
    ).strip().lower()
    creator_group_type = str(
        work_detail.get("creator_group_type")
        or (work_detail.get("creator") or {}).get("group_type")
        or ""
    ).strip().lower()
    folder_rel = str(work_detail.get("folder_rel_path") or "").replace("\\", "/").strip("/")
    if (
        creator_handle == LOCAL_FAV_HANDLE
        or folder_rel.startswith(f"{LOCAL_FAV_DIR_NAME}/")
        or creator_group_type == "author"
        or (creator_handle and not creator_handle.startswith("fav_"))
    ):
        raise OnlineActionError("本地收藏或作者检索目录中的本子未关联账号在线收藏夹，仅支持本地删除/拉黑")

    extra_meta = work_detail.get("extra_metadata") if isinstance(work_detail.get("extra_metadata"), dict) else {}
    folder_id = str(
        extra_meta.get("fav_fid")
        or (work_detail.get("creator") or {}).get("external_id")
        or DEFAULT_FAV_FID
    ).strip() or DEFAULT_FAV_FID

    adapter = JmClientAdapter(config, client_factory=client_factory, max_app_retries=1)
    if not adapter.has_credentials():
        raise OnlineActionError("未配置 JMComic 账号凭据，无法执行在线取消收藏")

    try:
        await adapter.delete_favorite_album(album_id, folder_id=folder_id)
    except JmClientError as exc:
        raise OnlineActionError(redact_secrets(str(exc), config)) from exc
    except Exception as exc:
        raise OnlineActionError(f"取消 JMComic 在线收藏失败: {redact_secrets(str(exc), config)}") from exc

    return {
        "ok": True,
        "source": "jmcomic",
        "work_id": album_id,
        "mode": "instant",
        "queued": False,
        "results": {"favorite": "removed"},
        "message": f"已取消 JMComic 在线收藏 (#{album_id})",
    }


def list_favorite_folders(
    config: dict[str, Any],
    db_creators: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """合并配置 known_collects 与本地库收藏夹；服务端不支持 move 到默认收藏(fid='0')，标记为不可选目标。"""
    from .fav_sync import fav_creator_handle, format_fav_dir

    db_by_fid: dict[str, dict[str, Any]] = {}
    for c in db_creators or []:
        handle = str(c.get("handle") or "").strip().lower()
        group_type = str(c.get("group_type") or "").strip().lower()
        if handle == LOCAL_FAV_HANDLE or group_type == "author":
            continue
        ext_id = str(c.get("external_id") or "").strip()
        if not ext_id and handle.startswith("fav_"):
            ext_id = handle[4:]
        if ext_id:
            db_by_fid[ext_id] = c

    known = (config.get("crawler") or {}).get("known_collects") if isinstance(config, dict) else []
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _append(fid: str, name: str, db_row: dict[str, Any] | None) -> None:
        clean_fid = str(fid or "").strip()
        if not clean_fid or clean_fid in seen:
            return
        seen.add(clean_fid)
        eff_name = (
            str(name or "").strip()
            or (str(db_row.get("display_name") or "").strip() if db_row else "")
            or ("默认收藏夹" if clean_fid == DEFAULT_FAV_FID else f"收藏夹 {clean_fid}")
        )
        folder_rel = (
            str(db_row.get("folder_rel_path") or "").replace("\\", "/").strip("/")
            if db_row
            else ""
        ) or format_fav_dir(eff_name, clean_fid)
        merged.append(
            {
                "folder_id": clean_fid,
                "name": eff_name,
                "handle": fav_creator_handle(clean_fid),
                "folder_rel_path": folder_rel,
                "external_id": clean_fid,
                "group_name": eff_name,
                "group_type": "favorites",
                "favcat": -1,
                "favcat_name": "",
                "creator_id": int(db_row["id"]) if db_row and db_row.get("id") else None,
                "can_be_target": clean_fid != DEFAULT_FAV_FID,
                "work_count": int(db_row.get("work_count") or 0) if db_row else 0,
            }
        )

    for item in known or []:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("id") or "").strip()
        if not fid:
            continue
        _append(fid, str(item.get("name") or ""), db_by_fid.get(fid))

    for fid, db_row in db_by_fid.items():
        _append(fid, str(db_row.get("display_name") or ""), db_row)

    return merged


async def move_favorite_work(
    work_detail: dict[str, Any],
    target_folder: dict[str, Any],
    config: dict[str, Any],
    ctx: MoveFavoriteContext,
    *,
    client_factory: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """调用 JMComic 远端接口将本子移动到指定自定义收藏夹分组。"""
    del ctx
    raw_wid = str(work_detail.get("work_id") or "").strip()
    album_id = extract_album_id(raw_wid)
    if not album_id or not album_id.isdigit():
        raise OnlineActionError(f"无效的 JMComic 本子 ID: {raw_wid}")

    creator_handle = str(
        work_detail.get("creator_handle")
        or (work_detail.get("creator") or {}).get("handle")
        or ""
    ).strip().lower()
    creator_group_type = str(
        work_detail.get("creator_group_type")
        or (work_detail.get("creator") or {}).get("group_type")
        or ""
    ).strip().lower()
    folder_rel = str(
        work_detail.get("creator_folder_rel_path")
        or work_detail.get("folder_rel_path")
        or ""
    ).replace("\\", "/").strip("/")
    is_local_fav = bool(
        creator_handle == LOCAL_FAV_HANDLE
        or folder_rel == LOCAL_FAV_DIR_NAME
        or folder_rel.startswith(f"{LOCAL_FAV_DIR_NAME}/")
    )
    if (
        creator_group_type == "author"
        or (not is_local_fav and creator_handle and not creator_handle.startswith("fav_"))
    ):
        raise OnlineActionError("作者检索目录中的本子未关联账号在线收藏夹，无法移动远端收藏夹")

    target_fid = str(target_folder.get("folder_id") or target_folder.get("external_id") or "").strip()
    target_name = str(target_folder.get("name") or target_fid).strip() or target_fid
    if not target_fid or target_fid == DEFAULT_FAV_FID:
        raise OnlineActionError("JMComic 服务端不支持移动到「全部收藏」，请选择自定义收藏夹分组")

    adapter = JmClientAdapter(config, client_factory=client_factory, max_app_retries=1)
    if not adapter.has_credentials():
        raise OnlineActionError("未配置 JMComic 账号凭据，无法移动在线收藏夹")

    try:
        if is_local_fav:
            await adapter.add_and_move_favorite_album(album_id, folder_id=target_fid)
        else:
            await adapter.move_favorite_album(album_id, folder_id=target_fid)
    except JmClientError as exc:
        raise OnlineActionError(redact_secrets(str(exc), config)) from exc
    except Exception as exc:
        raise OnlineActionError(f"移动 JMComic 收藏夹失败: {redact_secrets(str(exc), config)}") from exc

    action_msg = (
        f"已将本子 #{album_id} 收藏并移入「{target_name}」"
        if is_local_fav
        else f"已将本子 #{album_id} 移动至「{target_name}」"
    )
    return {
        "ok": True,
        "source": "jmcomic",
        "work_id": album_id,
        "mode": "instant",
        "queued": False,
        "message": action_msg,
        "extra_metadata_patch": {
            "fav_fid": target_fid,
            "fav_folder_name": target_name,
            "fav_name": target_name,
        },
    }


def _extract_item_title(info: dict[str, Any], album_id: str) -> str:
    if isinstance(info, dict):
        title = str(info.get("name") or info.get("title") or "").strip()
        if title:
            return title
    return f"JM{album_id}"


def _extract_item_tags(info: dict[str, Any]) -> list[str]:
    if not isinstance(info, dict):
        return []
    raw_tags = info.get("tags")
    if not isinstance(raw_tags, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for t in raw_tags:
        s = str(t or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= 12:
            break
    return out


async def _fetch_author_albums_for_preview(
    adapter: JmClientAdapter,
    author_name: str,
    *,
    effective_cfg: dict[str, Any],
    max_pages: int = 20,
) -> list[tuple[str, dict[str, Any]]]:
    """翻页拉取目标作者列表页元数据用于只读预演（带安全页数上限与限速）。"""
    collected: list[tuple[str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    limit_pages = max(1, min(50, int(max_pages or 20)))

    for page_num in range(1, limit_pages + 1):
        if page_num > 1:
            await adapter.pace_api()

        try:
            search_page = await adapter.search_author(author_name, page=page_num)
        except JmClientError as exc:
            if page_num == 1:
                raise RuntimeError(redact_secrets(str(exc), effective_cfg)) from exc
            break

        content = list(getattr(search_page, "content", None) or [])
        if not content and bool(getattr(search_page, "is_single_album", False)):
            single_album = getattr(search_page, "single_album", None)
            if single_album is not None:
                aid_single = extract_album_id(
                    str(getattr(single_album, "album_id", "") or getattr(single_album, "id", ""))
                )
                if aid_single:
                    content = [
                        (
                            aid_single,
                            {
                                "name": str(
                                    getattr(single_album, "name", "")
                                    or getattr(single_album, "title", "")
                                ),
                                "author": list(getattr(single_album, "authors", None) or []),
                                "tags": list(getattr(single_album, "tags", None) or []),
                            },
                        )
                    ]

        if not content:
            break

        added_in_page = 0
        for raw_aid, raw_info in content:
            aid = extract_album_id(str(raw_aid))
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)
            info = dict(raw_info) if isinstance(raw_info, dict) else {}
            collected.append((aid, info))
            added_in_page += 1

        if added_in_page == 0 or bool(getattr(search_page, "is_single_album", False)):
            break

        try:
            page_count = int(getattr(search_page, "page_count", 0) or 0)
        except Exception:
            page_count = 0
        if page_count > 0 and page_num >= page_count:
            break

    return collected


async def _preview_author_dedup(
    payload: dict[str, Any],
    config: dict[str, Any],
    ctx: dict[str, Any],
    *,
    client_factory: Callable[[dict[str, Any]], Any] | None = None,
    llm_client: Any = None,
) -> dict[str, Any]:
    """执行单作者只读去重预演（不下载、不写 DB、不写缓存）。"""
    target = str((payload or {}).get("target") or "").strip()
    if not target:
        raise ValueError("请输入或选择要预演的目标作者")

    t0 = time.monotonic()
    project_root = str((ctx or {}).get("project_root") or "").strip() or None
    normalized_cfg = normalize_jmcomic_config(config if isinstance(config, dict) else {})
    effective_cfg = apply_jmcomic_network_fallback(normalized_cfg, project_root=project_root)

    try:
        max_pages = max(1, min(50, int((payload or {}).get("max_pages") or 20)))
    except (TypeError, ValueError):
        max_pages = 20

    adapter = JmClientAdapter(effective_cfg, client_factory=client_factory, max_app_retries=1)
    raw_items = await _fetch_author_albums_for_preview(
        adapter, target, effective_cfg=effective_cfg, max_pages=max_pages
    )

    from .album_downloader import load_author_local_references, load_local_album_states

    db_path = str((ctx or {}).get("db_path") or "").strip()
    library_path = str((ctx or {}).get("library_path") or "").strip()
    local_states = await asyncio.to_thread(load_local_album_states, db_path) if db_path else {}
    disk_index = await asyncio.to_thread(scan_disk_album_index, library_path) if library_path else {}
    owned_ids: set[str] = set(local_states.keys()) | set(disk_index.keys())

    raw_ids = {aid for aid, _ in raw_items}
    local_refs = (
        await asyncio.to_thread(
            load_author_local_references,
            db_path,
            target,
            exclude_album_ids=raw_ids,
        )
        if db_path
        else []
    )

    policy = DedupPolicy.from_config(effective_cfg)
    raw_items, _html_tag_count = await enrich_missing_tags_for_dedup(
        raw_items,
        adapter=adapter,
        target_author=target,
        policy=policy,
        max_pages=max_pages,
    )
    llm_error = ""
    llm_invoked = False
    model_used = ""
    cache_key = ""
    post_download_key = ""
    llm_attempts = 0
    llm_usage: dict[str, int] | None = None
    llm_dropped: list[dict[str, Any]] = []
    rule_dropped: list[dict[str, Any]] = []
    filtered_by_author = 0
    selected_pairs: list[tuple[str, dict[str, Any]]] = []
    final_local_refs: list[dict[str, Any]] = list(local_refs)

    try:
        decision = await run_author_dedup_pipeline(
            raw_items,
            target_author=target,
            policy=policy,
            cfg=effective_cfg,
            owned_album_ids=owned_ids,
            local_references=local_refs,
            bypass_cache=True,
            llm_client=llm_client,
        )
        selected_pairs = list(decision.selected)
        filtered_by_author = int(decision.filtered_by_author)
        rule_dropped = list(decision.rule_dropped)
        llm_dropped = list(decision.llm_dropped)
        final_local_refs = list(decision.local_references)
        llm_invoked = bool(decision.llm_invoked)
        model_used = str(decision.model_used or "")
        cache_key = str(decision.cache_key or "")
        post_download_key = str(decision.post_download_key or "")
        llm_attempts = int(decision.llm_attempts or 0)
        llm_usage = dict(decision.llm_usage) if isinstance(decision.llm_usage, dict) else None
    except LlmDedupError as exc:
        llm_error = redact_secrets(str(exc), effective_cfg)
        llm_invoked = True
        llm_cfg = effective_cfg.get("llm") if isinstance(effective_cfg.get("llm"), dict) else {}
        model_used = str(llm_cfg.get("model") or "").strip()
        fallback_rule = deduplicate_author_albums(
            raw_items,
            target_author=target,
            policy=policy,
            owned_album_ids=owned_ids,
        )
        selected_pairs = list(fallback_rule.selected)
        filtered_by_author = int(fallback_rule.filtered_by_author)
        rule_dropped = list(fallback_rule.dropped)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    custom_excluded_count = sum(
        1 for d in llm_dropped if str(d.get("drop_type") or "") == "custom_exclusion"
    )

    kept_out = [
        {
            "id": aid,
            "title": _extract_item_title(info, aid),
            "tags": extract_item_signal_tags(info) or _extract_item_tags(info),
            "owned": aid in owned_ids,
        }
        for aid, info in selected_pairs
    ]

    rule_dropped_out = [
        {
            "dropped_id": str(d.get("dropped_id") or ""),
            "dropped_title": str(d.get("dropped_title") or ""),
            "kept_id": str(d.get("kept_id") or ""),
            "kept_title": str(d.get("kept_title") or ""),
            "reason": str(d.get("reason") or "规则初筛：同作品低优先级版本"),
        }
        for d in rule_dropped
    ]

    llm_dropped_out = [
        {
            "dropped_id": str(d.get("dropped_id") or ""),
            "dropped_title": str(d.get("dropped_title") or ""),
            "kept_id": d.get("kept_id"),
            "kept_title": str(d.get("kept_title") or ""),
            "kept_is_local_only": bool(d.get("kept_is_local_only")),
            "drop_type": str(d.get("drop_type") or "duplicate"),
            "reason": str(d.get("reason") or ""),
        }
        for d in llm_dropped
    ]

    local_refs_out = [
        {
            "id": str(r.get("id") or ""),
            "title": str(r.get("title") or ""),
            "tags": list(r.get("tags") or [])[:12],
            "owned": True,
            "local_only": True,
        }
        for r in final_local_refs
    ]

    cache_payload: dict[str, Any] | None = None
    if llm_invoked and not llm_error and cache_key:
        cache_payload = {
            "cache_key": cache_key,
            "post_download_key": post_download_key,
            "author": target,
            "model": model_used,
            "drops": llm_dropped_out,
        }

    return {
        "target": target,
        "llm_error": llm_error,
        "cache_payload": cache_payload,
        "summary": {
            "raw_count": len(raw_items),
            "filtered_count": filtered_by_author,
            "rule_dropped_count": len(rule_dropped_out),
            "llm_dropped_count": len(llm_dropped_out),
            "custom_excluded_count": custom_excluded_count,
            "kept_count": len(kept_out),
            "local_ref_count": len(local_refs_out),
            "llm_enabled": bool(policy.enabled and policy.llm_enabled),
            "llm_invoked": llm_invoked,
            "model_used": model_used,
            "elapsed_ms": elapsed_ms,
            "llm_attempts": llm_attempts,
            "llm_usage": llm_usage,
        },
        "items": {
            "llm_dropped": llm_dropped_out,
            "rule_dropped": rule_dropped_out,
            "kept": kept_out,
            "local_references": local_refs_out,
        },
    }


async def run_action(
    action: str,
    payload: dict[str, Any],
    config: dict[str, Any],
    ctx: dict[str, Any],
    *,
    client_factory: Callable[[dict[str, Any]], Any] | None = None,
    llm_client: Any = None,
) -> dict[str, Any]:
    """JMComic 通用动作分发入口（供 `/api/plugins/jmcomic/actions/{action}` 调用）。"""
    act = str(action or "").strip()
    if act == "preview_author_dedup":
        return await _preview_author_dedup(
            payload,
            config,
            ctx,
            client_factory=client_factory,
            llm_client=llm_client,
        )
    if act == "save_author_dedup_cache":
        raw_cache_payload = (payload or {}).get("cache_payload")
        if not isinstance(raw_cache_payload, dict):
            raw_cache_payload = payload if isinstance(payload, dict) else {}
        cache_path = str((ctx or {}).get("cache_path") or "").strip() or None
        return await asyncio.to_thread(
            save_llm_dedup_cache_snapshot,
            raw_cache_payload,
            cache_path=cache_path,
        )
    raise KeyError(f"JMComic 插件不支持动作: {act}")


def inspect_crawl_readiness(
    config: dict[str, Any],
    *,
    cdp_connected: bool = False,
    chrome_probed: bool = False,
    target_kind: str = "",
) -> dict[str, Any]:
    del cdp_connected, chrome_probed
    auth = (config or {}).get("auth") or {}
    has_creds = bool(str(auth.get("username") or "").strip() and str(auth.get("password") or "").strip())
    has_cookies = bool(str(auth.get("cookies") or "").strip())
    if has_creds:
        return {
            "ready": True,
            "auth_kind": "credentials",
            "reason": "已配置 JMComic 账号凭据",
        }
    if has_cookies:
        return {
            "ready": True,
            "auth_kind": "cookies",
            "reason": "已配置 JMComic Cookies",
        }
    if str(target_kind or "").strip().lower() == "collection":
        return {
            "ready": False,
            "auth_kind": "none",
            "reason": "同步 JMComic 在线收藏夹请先配置账号密码或 AVS Cookie",
        }
    return {
        "ready": True,
        "auth_kind": "public",
        "reason": "JMComic 作者与本子支持直接爬取",
    }


def resolve_single_crawl_target(
    config: dict[str, Any],
    target_ref: dict[str, Any],
    *,
    creator_row: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    ref_kind = str(target_ref.get("kind") or "").strip().lower()
    field = str(target_ref.get("field") or "").strip().lower()
    raw = str(
        target_ref.get("value")
        if target_ref.get("value") is not None
        else (creator_row.get("handle") if isinstance(creator_row, dict) else "")
    ).strip()

    if not raw:
        return None

    low = raw.lower()
    if low == "local_favorites":
        label = (
            str(target_ref.get("label") or "").strip()
            or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
            or "本地收藏"
        )
        return {
            "cli_token": "local_favorites",
            "dedup_key": "local_collection:local_favorites",
            "display_label": label,
            "target_kind": "local_collection",
        }

    if ref_kind == "collection" or low.startswith("fav_"):
        fid = raw[4:].strip() if low.startswith("fav_") else raw
        if not fid:
            return None
        token = f"fav_{fid}"
        known = ((config or {}).get("crawler") or {}).get("known_collects") or []
        known_name = ""
        for item in known:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == fid:
                known_name = str(item.get("name") or "").strip()
                break
        label = (
            str(target_ref.get("label") or "").strip()
            or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
            or known_name
            or f"收藏夹 {fid}"
        )
        return {
            "cli_token": token,
            "dedup_key": f"collection:{token}",
            "display_label": label,
            "target_kind": "collection",
        }

    if field == "targets.albums" or ref_kind == "work":
        aid = extract_album_id(raw) or raw
        return {
            "cli_token": aid,
            "dedup_key": f"work:{aid}",
            "display_label": str(target_ref.get("label") or f"JM{aid}").strip(),
            "target_kind": "work",
        }

    label = (
        str(target_ref.get("label") or "").strip()
        or (str(creator_row.get("display_name") or "").strip() if isinstance(creator_row, dict) else "")
        or raw
    )
    return {
        "cli_token": raw,
        "dedup_key": f"creator:{raw.lower()}",
        "display_label": label,
        "target_kind": "creator",
    }


__all__ = [
    "inspect_crawl_readiness",
    "inspect_folder_config_link",
    "link_folder_to_config",
    "list_favorite_folders",
    "move_favorite_work",
    "normalize_config",
    "relink_folder_to_config",
    "resolve_folder_role",
    "resolve_single_crawl_target",
    "resolve_targets",
    "run_action",
    "sync_collects",
    "unfavorite_work",
    "unlink_folder_from_config",
]
