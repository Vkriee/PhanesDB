"""
捕猎候选「收编 / 丢弃」主库入库与清理服务 (plugins/hunter/promote_service.py)。

设计红线：
- 候选图默认只存在 plugins/hunter/data/staging/<session_id>/ 与 hunter_sessions.db
- 仅用户显式点击「收编」或「收编并收藏」时，才将文件移入 hunter 正式图库目录，
  并通过标准 MediaDatabase (user_version = 4) 写入 plugins/hunter/data/hunter.db
- 点击「丢弃」时物理删除暂存文件并在 hunt_candidates 标记 rejected（作为去重黑名单），绝不触碰主图库
"""

from __future__ import annotations

import io
import os
import re
import time
from typing import Any

from core.db import MediaDatabase
from core.media_probe import classify_media_ext, probe_media_file
from core.plugin_sdk import atomic_promote_file, resolve_plugin_library_path
from .sources.base import BooruCandidate, parse_ext
from .wanderer import DEFAULT_UA, BooruWanderer

_WIN_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


async def download_original_for_candidate(
    candidate: dict[str, Any],
    plugin_cfg: dict[str, Any],
) -> tuple[bytes | None, str]:
    """
    用户显式点击「入库 / 收藏」时，按需下载候选作品原图。
    - 若原图下载失败（外网波动/已删稿），返回 (None, '') 由上层回退使用本地高清预览图入库
    """
    orig_url = str(candidate.get("original_url") or "").strip()
    if not orig_url:
        return None, ""

    import httpx

    cand_obj = BooruCandidate(
        source_site=str(candidate.get("source_site") or ""),
        source_work_id=str(candidate.get("source_work_id") or ""),
        source_url=str(candidate.get("source_url") or ""),
        title=str(candidate.get("title") or ""),
        artist_name="",
        preview_url=str(candidate.get("preview_url") or ""),
        original_url=orig_url,
        tags=list(candidate.get("suggested_tags") or []),
        score=0,
        width=int(candidate.get("width") or 0),
        height=int(candidate.get("height") or 0),
        published_at=0,
        ext=parse_ext(orig_url),
        review_url=str(candidate.get("preview_url") or ""),
    )
    wanderer = BooruWanderer(
        plugin_cfg.get("sources") or {},
        auth_cfg=plugin_cfg.get("auth") or {},
    )
    from core.plugin_sdk import build_httpx_proxy_kwargs, resolve_plugin_proxy_settings

    proxy_url, use_system_proxy = resolve_plugin_proxy_settings(plugin_cfg)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=40.0, write=15.0, pool=10.0),
            headers={"User-Agent": DEFAULT_UA},
            follow_redirects=True,
            **build_httpx_proxy_kwargs(proxy_url, use_system_proxy),
        ) as client:
            data, ext = await wanderer.download_candidate_original(client, cand_obj)
            if data:
                return data, (ext or cand_obj.ext or ".jpg")
    except Exception:
        pass
    return None, ""


def sanitize_win_name(name: str, fallback: str = "item") -> str:
    cleaned = _WIN_BAD_RE.sub("_", str(name or "")).strip(" .")
    return cleaned or fallback


def resolve_hunter_library_root(plugin_dir: str, plugin_cfg: dict[str, Any]) -> str:
    return resolve_plugin_library_path(plugin_dir, plugin_cfg)


_FORMAT_TO_EXT = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "GIF": ".gif",
    "BMP": ".bmp",
}


def _validate_image_bytes(data: bytes | None) -> tuple[bool, str]:
    """校验下载到的原图字节确实是可解码图片（拦截 HTML 错误页/空文件/损坏截断），返回 (是否有效, 真实扩展名)。"""
    if not data or len(data) < 32:
        return False, ""
    try:
        from PIL import Image, ImageFile

        ImageFile.LOAD_TRUNCATED_IMAGES = True
        Image.MAX_IMAGE_PIXELS = None
        with Image.open(io.BytesIO(data)) as im:
            fmt = str(im.format or "").upper()
            im.verify()
        return True, _FORMAT_TO_EXT.get(fmt, "")
    except Exception:
        return False, ""


def promote_candidate_to_library(
    *,
    store: Any,
    session: dict[str, Any],
    candidate: dict[str, Any],
    plugin_dir: str,
    plugin_cfg: dict[str, Any],
    hunter_db: MediaDatabase,
    also_favorite: bool = False,
    original_bytes: bytes | None = None,
    original_ext: str | None = None,
) -> dict[str, Any]:
    """将一条暂存候选收编进正式图库 (plugins/hunter/data/hunter.db)。"""
    staging_path = str(candidate.get("staging_path") or "").strip()
    has_staging = bool(staging_path and os.path.isfile(staging_path))

    valid_orig, detected_ext = _validate_image_bytes(original_bytes)
    if not valid_orig:
        original_bytes = None
        original_ext = None

    if not original_bytes and not has_staging:
        raise FileNotFoundError("暂存图不存在且原图下载失败，无法收编")

    lib_root = resolve_hunter_library_root(plugin_dir, plugin_cfg)
    site = sanitize_win_name(str(candidate.get("source_site") or "booru"))
    folder_rel = f"hunter_{site}"
    dest_dir = os.path.join(lib_root, folder_rel)
    os.makedirs(dest_dir, exist_ok=True)

    downloaded_original = False
    wid = sanitize_win_name(str(candidate.get("source_work_id") or candidate.get("id") or "item"))
    if original_bytes:
        ext = (detected_ext or str(original_ext or ".jpg")).lower()
        if not ext.startswith("."):
            ext = "." + ext
        fname = sanitize_win_name(f"{wid}{ext}")
        dest_path = os.path.join(dest_dir, fname)
        part_path = dest_path + ".part"
        with open(part_path, "wb") as f:
            f.write(original_bytes)
        os.replace(part_path, dest_path)
        downloaded_original = True
        if has_staging and os.path.abspath(staging_path) != os.path.abspath(dest_path):
            try:
                os.remove(staging_path)
            except OSError:
                pass
    else:
        _, raw_ext = os.path.splitext(os.path.basename(staging_path))
        ext = raw_ext.lower() if raw_ext else ".jpg"
        fname = sanitize_win_name(f"{wid}{ext}")
        dest_path = os.path.join(dest_dir, fname)
        if os.path.abspath(staging_path) != os.path.abspath(dest_path):
            atomic_promote_file(staging_path, dest_path)

    rel_path = os.path.relpath(dest_path, lib_root).replace("\\", "/")
    probe = probe_media_file(dest_path)
    width = int(probe.width or candidate.get("width") or 0)
    height = int(probe.height or candidate.get("height") or 0)
    file_size = os.path.getsize(dest_path)
    file_mtime = int(os.path.getmtime(dest_path))

    # 合并标签：若开启 write_session_tags 则附带当前会话正向标签
    tag_names: list[str] = []
    seen_low: set[str] = set()
    raw_tags = list(candidate.get("suggested_tags") or [])
    if (plugin_cfg.get("runtime") or {}).get("write_session_tags", True):
        raw_tags.extend((session.get("policy") or {}).get("positive_tags") or [])
    for t in raw_tags:
        s = str(t or "").strip().lstrip("#")
        if s and s.lower() not in seen_low:
            seen_low.add(s.lower())
            tag_names.append(s)

    creator_handle = f"hunter_{site}"
    creator_disp = site.upper()

    work_id = f"{candidate['source_site']}_{candidate['source_work_id']}"
    now = int(time.time())
    work_item = {
        "source": "hunter",
        "work_id": work_id,
        "creator_handle": creator_handle,
        "creator_display_name": creator_disp,
        "folder_rel_path": folder_rel,
        "library_root": lib_root,
        "source_url": str(candidate.get("source_url") or ""),
        "title": str(candidate.get("title") or work_id),
        "published_at": now,
        "crawled_at": now,
        "tags": [{"name": t, "namespace": "hunter"} for t in tag_names],
        "extra_metadata": {
            "hunt_session_id": session["id"],
            "source_site": candidate.get("source_site"),
            "site_score": candidate.get("taste_score"),
        },
        "media_files": [
            {
                "media_index": 0,
                "rel_path": rel_path,
                "library_root": lib_root,
                "original_url": str(candidate.get("original_url") or candidate.get("preview_url") or ""),
                "media_type": classify_media_ext(dest_path) or "image",
                "width": width,
                "height": height,
                "duration_ms": 0,
                "bitrate": 0,
                "file_size": file_size,
                "file_mtime": file_mtime,
            }
        ],
    }

    # 先通过单事务原子写入创作者 + 作品 + 刷新 work_count，消除并发读取时可见 work_count=0 的中间态
    hunter_db.upsert_crawled_works_batch([work_item])
    hunter_db.upsert_creator_profile(
        {
            "source": "hunter",
            "external_id": site,
            "handle": creator_handle,
            "display_name": creator_disp,
            "library_root": lib_root,
            "folder_rel_path": folder_rel,
        }
    )
    row = hunter_db._get_conn().execute(
        "SELECT id FROM works WHERE source = 'hunter' AND work_id = ? LIMIT 1",
        (work_id,),
    ).fetchone()
    work_row_id = int(row["id"]) if row is not None else None

    if also_favorite and work_row_id is not None:
        hunter_db.toggle_work_favorite(work_row_id, True)

    updated_cand = store.update_candidate_decision(
        int(candidate["id"]),
        "accepted",
        work_row_id=work_row_id,
        staging_path=dest_path,
    )

    stats = dict(session.get("stats") or {})
    stats["kept_count"] = int(stats.get("kept_count") or 0) + 1
    if also_favorite:
        stats["starred_count"] = int(stats.get("starred_count") or 0) + 1
    updated_sess = store.update_session(session["id"], {"stats": stats})

    return {
        "candidate": updated_cand,
        "session": updated_sess,
        "work_row_id": work_row_id,
        "dest_path": dest_path,
        "downloaded_original": downloaded_original,
    }


def reject_candidate(
    *,
    store: Any,
    session: dict[str, Any],
    candidate: dict[str, Any],
    decision: str = "rejected",
) -> dict[str, Any]:
    """丢弃或踩候选：删除暂存原图并写入黑名单，绝不写入主库。"""
    staging_path = str(candidate.get("staging_path") or "").strip()
    removed_file = False
    if staging_path and os.path.isfile(staging_path):
        try:
            os.remove(staging_path)
            removed_file = True
        except OSError:
            pass

    updated_cand = store.update_candidate_decision(
        int(candidate["id"]),
        decision,
        staging_path="",
    )
    stats = dict(session.get("stats") or {})
    stats["rejected_count"] = int(stats.get("rejected_count") or 0) + 1
    updated_sess = store.update_session(session["id"], {"stats": stats})
    return {
        "candidate": updated_cand,
        "session": updated_sess,
        "removed_file": removed_file,
    }
