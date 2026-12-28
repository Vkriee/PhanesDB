"""JMComic 单话/多话本子下载器与章节级断点续传 (plugins/jmcomic/album_downloader.py)。

职责：
1. 读取本地 `jmcomic.db` 已有本子与章节完成状态 (`load_local_album_states`)
2. 扫描本地目录已有合法媒体页并清理中断残片 (`.part` / `.part.mp4`)
3. 自动区分单话（2 级目录）与多话（3 级章节目录），支持单话升级多话无缝迁移
4. 章节级增量追更：已完成且磁盘完整的旧章节零请求跳过，连载本子仅补下新增或未完成章节
5. 并发页面下载 + 魔数校验重试 + 解混淆/GIF 转 MP4 + 实时 `file_saved` 与 `works_batch` 事件上报
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import sqlite3
from typing import Any, Callable

from core.creeper import logger
from core.llm.title_translator import translate_and_extract_title
from core.media_probe import classify_media_ext
from core.plugin_sdk import get_spider_blacklisted_ids

from .client_adapter import JmAuthError, JmClientAdapter, JmClientError, JmNotFoundError
from .config import LOCAL_FAV_DIR_NAME, redact_secrets
from .dedup import author_matches_target
from .fav_sync import (
    build_album_work_payload,
    fav_creator_handle,
    format_album_dir,
    format_chapter_dir,
)
from .image_decoder import ImageDecodeResult, InvalidImageDataError, JmImageDecoder

_PAGE_FILE_RE = re.compile(r"^(\d+)\.([A-Za-z0-9]+)$")
_CHAPTER_PREFIX_RE = re.compile(r"^(\d+)(?:[_\-\s]+.*)?$")
_TITLE_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "title_translation_cache.json")


def _is_temp_artifact(filename: str) -> bool:
    low = filename.lower()
    return low.endswith((".part", ".tmp")) or ".part." in low or ".tmp." in low


def cleanup_temp_artifacts(dir_path: str) -> int:
    """清理指定目录及子目录中的 `.part` / `.tmp` / `.part.mp4` 下载转码残片。"""
    if not dir_path or not os.path.isdir(dir_path):
        return 0
    removed = 0
    for root, _dirs, files in os.walk(dir_path):
        for fname in files:
            if _is_temp_artifact(fname):
                try:
                    os.remove(os.path.join(root, fname))
                    removed += 1
                except OSError:
                    pass
    return removed


def scan_existing_pages(abs_dir: str) -> tuple[dict[int, str], bool]:
    """扫描单个目录内已完整落盘的页码文件 `{page_num: abs_path}`，同时返回是否存在临时残片。"""
    pages: dict[int, str] = {}
    has_temp = False
    if not abs_dir or not os.path.isdir(abs_dir):
        return pages, has_temp
    try:
        with os.scandir(abs_dir) as entries:
            for ent in entries:
                if not ent.is_file(follow_symlinks=False) or ent.name.startswith("."):
                    continue
                if _is_temp_artifact(ent.name):
                    has_temp = True
                    continue
                if classify_media_ext(ent.name) is None:
                    continue
                m = _PAGE_FILE_RE.match(ent.name)
                if not m:
                    continue
                try:
                    st = ent.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                pnum = int(m.group(1))
                if pnum not in pages or ent.name.lower().endswith(".mp4"):
                    pages[pnum] = ent.path
    except OSError:
        return pages, has_temp
    return pages, has_temp


def load_local_album_replicas(db_path: str) -> dict[str, list[dict[str, Any]]]:
    """从本地 `jmcomic.db` 加载所有活跃本子的多副本状态（`aid -> [state, ...]`）。"""
    if not db_path or not os.path.isfile(db_path):
        return {}
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        rows = conn.execute(
            """
            SELECT w.work_id, w.cover_rel_path, w.media_count, w.extra_metadata_json,
                   c.handle, c.external_id, c.display_name, c.folder_rel_path,
                   COALESCE(c.group_type, '') AS group_type
            FROM works w
            LEFT JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'jmcomic' AND w.trashed_at = 0
            ORDER BY w.id ASC
            """
        ).fetchall()
        replicas: dict[str, list[dict[str, Any]]] = {}
        for work_id, cover_rel, media_cnt, raw_meta, c_handle, c_ext_id, c_name, c_folder, c_gt in rows:
            aid = str(work_id or "").strip()
            if not aid:
                continue
            try:
                parsed = json.loads(raw_meta) if raw_meta else {}
                meta = parsed if isinstance(parsed, dict) else {}
            except Exception:
                meta = {}
            parts = [p for p in str(cover_rel or "").replace("\\", "/").strip("/").split("/") if p]
            raw_chapters = meta.get("chapters")
            chapters = [c for c in raw_chapters if isinstance(c, dict)] if isinstance(raw_chapters, list) else []
            state = {
                "album_id": aid,
                "handle": str(c_handle or "").strip(),
                "group_type": str(c_gt or "").strip().lower(),
                "fid": str(c_ext_id or meta.get("fav_fid") or "").strip(),
                "fav_name": str(c_name or meta.get("fav_name") or "").strip(),
                "fav_dir": str(c_folder or "").strip(),
                "album_dir_name": parts[1] if len(parts) >= 2 else "",
                "media_count": int(media_cnt or 0),
                "total_pages": int(meta.get("total_pages") or media_cnt or 0),
                "episode_count": int(meta.get("episode_count") or (len(chapters) if chapters else 1)),
                "update_date": str(meta.get("update_date") or "").strip(),
                "download_completed": bool(meta.get("download_completed")),
                "chapters": chapters,
            }
            replicas.setdefault(aid, []).append(state)
        return replicas
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def find_local_album_state(
    replicas: dict[str, list[dict[str, Any]]],
    aid: str,
    target_dir: str,
) -> dict[str, Any] | None:
    """按 `(aid, target_dir)` 精确查找指定目录侧的本子状态。"""
    norm_target = os.path.normcase(str(target_dir or "").strip())
    if not aid or not norm_target:
        return None
    for st in replicas.get(aid) or []:
        if os.path.normcase(str(st.get("fav_dir") or "").strip()) == norm_target:
            return st
    return None


def find_any_complete_album_state(
    replicas: dict[str, list[dict[str, Any]]],
    aid: str,
    *,
    exclude_dir: str = "",
) -> dict[str, Any] | None:
    """按 `aid` 查找任意其他目录的已有副本状态（优先已完成且收藏夹侧副本）。"""
    norm_ex = os.path.normcase(str(exclude_dir or "").strip()) if exclude_dir else ""
    candidates = [
        st
        for st in (replicas.get(aid) or [])
        if str(st.get("fav_dir") or "").strip()
        and (not norm_ex or os.path.normcase(str(st.get("fav_dir") or "").strip()) != norm_ex)
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda s: (
            bool(s.get("download_completed")),
            str(s.get("group_type") or "") != "author",
            int(s.get("media_count") or 0),
        ),
        reverse=True,
    )
    return candidates[0]


def load_local_album_states(db_path: str) -> dict[str, dict[str, Any]]:
    """从本地 `jmcomic.db` 加载所有已入库本子的代表完成状态（保持 `aid -> state` 向后兼容）。"""
    replicas = load_local_album_replicas(db_path)
    states: dict[str, dict[str, Any]] = {}
    for aid, items in replicas.items():
        if not items:
            continue
        best = max(
            items,
            key=lambda s: (
                bool(s.get("download_completed")),
                str(s.get("group_type") or "") != "author",
                int(s.get("media_count") or 0),
            ),
        )
        states[aid] = best
    return states


def load_trashed_album_rules(db_path: str) -> dict[str, list[dict[str, str]]]:
    """加载回收站中的 JMComic 本子条目（含 `action_type` 与归属侧信息），用于单侧回收站隔离判定。"""
    if not db_path or not os.path.isfile(db_path):
        return {}
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        rows = conn.execute(
            """
            SELECT w.work_id,
                   COALESCE(t.action_type, 'delete') AS action_type,
                   COALESCE(c.group_type, '') AS group_type,
                   COALESCE(c.handle, '') AS handle,
                   COALESCE(c.folder_rel_path, '') AS folder_rel_path
            FROM works w
            LEFT JOIN trash_items t ON t.work_row_id = w.id
            LEFT JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'jmcomic' AND w.trashed_at > 0
            """
        ).fetchall()
        rules: dict[str, list[dict[str, str]]] = {}
        for work_id, action_type, group_type, handle, folder_rel in rows:
            aid = str(work_id or "").strip()
            if not aid:
                continue
            rules.setdefault(aid, []).append(
                {
                    "action_type": str(action_type or "delete").strip().lower(),
                    "group_type": str(group_type or "").strip().lower(),
                    "handle": str(handle or "").strip(),
                    "folder_rel_path": str(folder_rel or "").replace("\\", "/").strip("/"),
                }
            )
        return rules
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def is_album_blocked_by_trash(
    trashed_rules: dict[str, list[dict[str, str]]],
    aid: str,
    *,
    target_dir: str = "",
    target_handle: str = "",
    target_group_type: str = "",
) -> bool:
    """按 `(creator/folder, action_type)` 隔离判定某侧是否应跳过回收站本子：
    - `blacklist` 全局跳过；
    - `unfavorite` 或收藏夹侧普通删除仅拦截收藏夹侧（`group_type in ('', 'favorites')`）；
    - 作者侧普通删除仅拦截对应同一作者/目录侧，双侧互不连坐。
    """
    entries = trashed_rules.get(str(aid or "").strip())
    if not entries:
        return False
    norm_dir = os.path.normcase(str(target_dir or "").replace("\\", "/").strip("/"))
    clean_handle = str(target_handle or "").strip()
    eff_gt = str(target_group_type or "").strip().lower()

    for tr in entries:
        act = str(tr.get("action_type") or "delete").lower()
        tr_gt = str(tr.get("group_type") or "").lower()
        tr_handle = str(tr.get("handle") or "").strip()
        tr_dir = os.path.normcase(str(tr.get("folder_rel_path") or "").replace("\\", "/").strip("/"))

        if act == "blacklist":
            return True
        if clean_handle and tr_handle and tr_handle == clean_handle:
            return True
        if norm_dir and tr_dir and tr_dir == norm_dir:
            return True
        if eff_gt in ("", "favorites") and tr_gt in ("", "favorites"):
            return True
    return False


def load_album_clone_payload(db_path: str, aid: str, src_dir: str) -> dict[str, Any] | None:
    """按需单本回查 `jmcomic.db`，构造可供硬链接投影克隆的完整 `works_batch` 载荷。"""
    clean_aid = str(aid or "").strip()
    if not clean_aid or not db_path or not os.path.isfile(db_path):
        return None
    norm_src = os.path.normcase(str(src_dir or "").replace("\\", "/").strip("/"))
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT w.*, c.handle AS c_handle, c.display_name AS c_display_name,
                   c.folder_rel_path AS c_folder_rel_path, COALESCE(c.group_type, '') AS c_group_type
            FROM works w
            JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'jmcomic' AND w.work_id = ? AND w.trashed_at = 0
            ORDER BY w.id ASC
            """,
            (clean_aid,),
        ).fetchall()
        if not rows:
            return None
        chosen = None
        for r in rows:
            if norm_src and os.path.normcase(str(r["c_folder_rel_path"] or "").replace("\\", "/").strip("/")) == norm_src:
                chosen = r
                break
        if chosen is None:
            chosen = rows[0]

        media_rows = conn.execute(
            """
            SELECT media_index, rel_path, original_url, media_type, width, height,
                   duration_ms, bitrate, file_size, alt_text
            FROM media_files
            WHERE work_id = ?
            ORDER BY media_index ASC
            """,
            (int(chosen["id"]),),
        ).fetchall()
        if not media_rows:
            return None

        try:
            tags_parsed = json.loads(chosen["tags_json"]) if chosen["tags_json"] else []
            tags_list = tags_parsed if isinstance(tags_parsed, list) else []
        except Exception:
            tags_list = []
        try:
            meta_parsed = json.loads(chosen["extra_metadata_json"]) if chosen["extra_metadata_json"] else {}
            extra_meta = meta_parsed if isinstance(meta_parsed, dict) else {}
        except Exception:
            extra_meta = {}

        media_files = [
            {
                "media_index": int(mr["media_index"] or 0),
                "rel_path": str(mr["rel_path"] or "").replace("\\", "/").strip("/"),
                "original_url": str(mr["original_url"] or ""),
                "media_type": str(mr["media_type"] or "image"),
                "width": int(mr["width"] or 0),
                "height": int(mr["height"] or 0),
                "duration_ms": int(mr["duration_ms"] or 0),
                "bitrate": int(mr["bitrate"] or 0),
                "file_size": int(mr["file_size"] or 0),
                "alt_text": str(mr["alt_text"] or ""),
            }
            for mr in media_rows
        ]
        cover_parts = [p for p in str(chosen["cover_rel_path"] or "").replace("\\", "/").strip("/").split("/") if p]
        actual_src_dir = str(chosen["c_folder_rel_path"] or "").replace("\\", "/").strip("/") or (
            cover_parts[0] if cover_parts else str(src_dir or "").strip()
        )
        actual_album_dir = cover_parts[1] if len(cover_parts) >= 2 else ""
        if not actual_album_dir and media_files:
            mparts = [p for p in media_files[0]["rel_path"].split("/") if p]
            if len(mparts) >= 2:
                actual_album_dir = mparts[1]

        return {
            "source": "jmcomic",
            "work_id": clean_aid,
            "creator_handle": str(chosen["c_handle"] or "").strip(),
            "creator_display_name": str(chosen["c_display_name"] or "").strip(),
            "creator_group_type": str(chosen["c_group_type"] or "").strip().lower(),
            "folder_rel_path": f"{actual_src_dir}/{actual_album_dir}" if actual_album_dir else actual_src_dir,
            "source_url": str(chosen["source_url"] or f"https://18comic.vip/album/{clean_aid}/"),
            "title": str(chosen["title"] or f"JM{clean_aid}"),
            "content_text": str(chosen["content_text"] or ""),
            "author_name": str(chosen["author_name"] or ""),
            "tags": tags_list,
            "like_count": int(chosen["like_count"] or 0),
            "view_count": int(chosen["view_count"] or 0),
            "reply_count": int(chosen["reply_count"] or 0),
            "published_at": int(chosen["published_at"] or 0),
            "extra_metadata": extra_meta,
            "media_files": media_files,
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def rewrite_album_payload_for_target(
    base_payload: dict[str, Any],
    *,
    src_dir: str,
    src_album_dir: str,
    target_dir: str,
    target_album_dir: str,
    target_handle: str,
    target_display_name: str,
    target_group_type: str,
    library_path: str,
    fid: str = "",
    fav_name: str = "",
    is_local: bool = False,
) -> dict[str, Any]:
    """克隆本子完整入库载荷，精确重写 `{src_dir}/{src_album_dir}/` → `{target_dir}/{target_album_dir}/` 与归属元数据。"""
    cloned = copy.deepcopy(base_payload)
    old_prefix = f"{src_dir.replace(chr(92), '/').strip('/')}/{src_album_dir.replace(chr(92), '/').strip('/')}/"
    new_prefix = f"{target_dir.replace(chr(92), '/').strip('/')}/{target_album_dir.replace(chr(92), '/').strip('/')}/"
    old_prefix_low = old_prefix.lower()

    rewritten_media: list[dict[str, Any]] = []
    for entry in cloned.get("media_files") or []:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        rel = str(item.get("rel_path") or "").replace("\\", "/").strip("/")
        if rel.lower().startswith(old_prefix_low):
            rel = new_prefix + rel[len(old_prefix):]
        else:
            parts = [p for p in rel.split("/") if p]
            if len(parts) >= 3:
                rel = new_prefix + "/".join(parts[2:])
            elif len(parts) == 2:
                rel = new_prefix + parts[-1]
        item["rel_path"] = rel
        rewritten_media.append(item)

    eff_gt = str(target_group_type or "").strip().lower() or "favorites"
    extra_meta = dict(cloned.get("extra_metadata") or {})
    if eff_gt == "author":
        extra_meta["fav_fid"] = ""
        extra_meta["fav_name"] = ""
    else:
        is_online_fav = (not is_local) and str(target_handle or "").startswith("fav_")
        extra_meta["fav_fid"] = str(fid or "") if is_online_fav else ""
        extra_meta["fav_name"] = str(fav_name or target_display_name or "").strip()

    cloned["creator_handle"] = str(target_handle).strip()
    cloned["creator_display_name"] = str(target_display_name).strip()
    cloned["creator_group_type"] = eff_gt
    cloned["library_root"] = os.path.abspath(library_path)
    cloned["folder_rel_path"] = f"{target_dir}/{target_album_dir}"
    cloned["extra_metadata"] = extra_meta
    cloned["media_files"] = rewritten_media
    return cloned


def _parse_work_tags_json(raw_tags_json: Any) -> list[str]:
    """从 works.tags_json 提取去重保序的标签名列表。"""
    if not raw_tags_json:
        return []
    try:
        parsed = json.loads(raw_tags_json) if isinstance(raw_tags_json, str) else raw_tags_json
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        elif isinstance(item, str):
            name = item.strip()
        else:
            continue
        if not name:
            continue
        key = name.lower()
        if key not in seen:
            seen.add(key)
            out.append(name)
    return out


def load_author_local_references(
    db_path: str,
    target_author: str,
    *,
    exclude_album_ids: set[str] | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """只读查询本地 `jmcomic.db` 中同作者且未出现在线上候选集的活跃本子，供 LLM 去重参考。"""
    target_clean = str(target_author or "").strip()
    max_limit = max(0, int(limit))
    if not target_clean or max_limit <= 0 or not db_path or not os.path.isfile(db_path):
        return []

    excluded = {str(aid).strip() for aid in (exclude_album_ids or set()) if str(aid).strip()}
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        rows = conn.execute(
            """
            SELECT w.work_id, w.title, w.tags_json, w.author_handle, w.author_name, c.handle
            FROM works w
            LEFT JOIN creators c ON c.id = w.creator_id
            WHERE w.source = 'jmcomic' AND w.trashed_at = 0
            ORDER BY w.published_at DESC, w.id DESC
            """
        ).fetchall()
        refs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for work_id, title, raw_tags, w_author_handle, w_author_name, c_handle in rows:
            aid = str(work_id or "").strip()
            if not aid or aid in excluded or aid in seen_ids:
                continue
            author_candidates = [
                s
                for s in (
                    str(c_handle or "").strip(),
                    str(w_author_handle or "").strip(),
                    str(w_author_name or "").strip(),
                )
                if s
            ]
            # 无任何作者元数据时绝不保守放行，防止误将其他作品当作目标作者参考
            if not author_candidates:
                continue
            if not author_matches_target({"authors": author_candidates}, target_clean):
                continue
            seen_ids.add(aid)
            refs.append(
                {
                    "id": aid,
                    "title": str(title or "").strip(),
                    "tags": _parse_work_tags_json(raw_tags),
                    "owned": True,
                    "local_only": True,
                }
            )
            if len(refs) >= max_limit:
                break
        return refs
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _parse_episodes(album_detail: Any, album_id: str, album_title: str) -> list[tuple[int, str, str]]:
    """标准化 JmAlbumDetail.episode_list 为 [(seq_index, photo_id, chapter_title), ...]。"""
    raw_eps = list(getattr(album_detail, "episode_list", None) or [])
    if not raw_eps:
        return [(1, str(album_id), str(album_title or "第1话"))]
    out: list[tuple[int, str, str]] = []
    seen_pids: set[str] = set()
    for ep in raw_eps:
        if isinstance(ep, (tuple, list)) and len(ep) >= 1:
            pid = str(ep[0]).strip()
            ep_title = str(ep[2] or "").strip() if len(ep) >= 3 else ""
        elif isinstance(ep, dict):
            pid = str(ep.get("photo_id") or ep.get("id") or "").strip()
            ep_title = str(ep.get("title") or ep.get("name") or "").strip()
        else:
            pid, ep_title = str(ep).strip(), ""
        if not pid or pid in seen_pids:
            continue
        seen_pids.add(pid)
        seq = len(out) + 1
        out.append((seq, pid, ep_title or f"第{seq}话"))
    return out or [(1, str(album_id), str(album_title or "第1话"))]


def _make_media_entry(
    media_index: int,
    rel_path: str,
    original_url: str,
    file_size: int,
    *,
    media_type: str | None = None,
    width: int = 0,
    height: int = 0,
) -> dict[str, Any]:
    if not media_type:
        ext = os.path.splitext(rel_path)[1].lower()
        media_type = "video" if ext == ".mp4" else ("gif" if ext == ".gif" else "image")
    return {
        "media_index": int(media_index),
        "rel_path": rel_path.replace("\\", "/"),
        "original_url": str(original_url or ""),
        "media_type": media_type,
        "width": int(width or 0),
        "height": int(height or 0),
        "duration_ms": 0,
        "bitrate": 0,
        "file_size": max(0, int(file_size or 0)),
        "alt_text": "",
    }


def _resolve_existing_chapter_dir(
    abs_album_dir: str,
    seq_idx: int,
    photo_id: str,
    ch_title: str,
    prev_chapters: list[dict[str, Any]],
) -> str:
    """复用已有章节目录名（避免远端章节改名产生重复目录），不存在时按规范生成。"""
    for pc in prev_chapters:
        if str(pc.get("photo_id") or "").strip() == str(photo_id):
            dname = str(pc.get("dir_name") or "").strip()
            if dname and os.path.isdir(os.path.join(abs_album_dir, dname)):
                return dname
    if os.path.isdir(abs_album_dir):
        try:
            with os.scandir(abs_album_dir) as entries:
                for ent in entries:
                    if not ent.is_dir(follow_symlinks=False) or ent.name.startswith("."):
                        continue
                    m = _CHAPTER_PREFIX_RE.match(ent.name)
                    if m and int(m.group(1)) == seq_idx:
                        return ent.name
        except OSError:
            pass
    return format_chapter_dir(seq_idx, ch_title)


def _upgrade_single_to_multi_chapter_dir(abs_album_dir: str, first_ch_dir: str) -> None:
    """若某单话本子连载新增第 2 话，将原根目录直接页文件无缝迁入第 1 话子目录。"""
    direct_pages, _ = scan_existing_pages(abs_album_dir)
    if not direct_pages:
        return
    dst_dir = os.path.join(abs_album_dir, first_ch_dir)
    os.makedirs(dst_dir, exist_ok=True)
    for fp in direct_pages.values():
        dst_fp = os.path.join(dst_dir, os.path.basename(fp))
        if not os.path.exists(dst_fp):
            try:
                shutil.move(fp, dst_fp)
            except OSError:
                pass


upgrade_single_to_multi_chapter_dir = _upgrade_single_to_multi_chapter_dir


def _find_prev_chapter_meta(
    prev_chapters: list[dict[str, Any]],
    *,
    photo_id: str,
    seq_idx: int,
    dir_name: str,
) -> dict[str, Any] | None:
    for pc in prev_chapters:
        if photo_id and str(pc.get("photo_id") or "").strip() == str(photo_id):
            return pc
    low = dir_name.lower()
    for pc in prev_chapters:
        if low and str(pc.get("dir_name") or "").strip().lower() == low:
            return pc
    for pc in prev_chapters:
        try:
            if int(pc.get("index") or 0) == seq_idx:
                return pc
        except (TypeError, ValueError):
            pass
    return None


def _extract_photo_images(photo_detail: Any) -> list[dict[str, str]]:
    """从 JmPhotoDetail 提取全部待下载图片描述符（兼容真实 JmPhotoDetail 与测试 mock）。"""
    page_arr = list(getattr(photo_detail, "page_arr", None) or [])
    scramble_id = str(getattr(photo_detail, "scramble_id", "") or "")
    photo_id = str(getattr(photo_detail, "photo_id", "") or "")
    images: list[dict[str, str]] = []

    if hasattr(photo_detail, "create_image_detail") and page_arr:
        for i in range(len(page_arr)):
            img = photo_detail.create_image_detail(i)
            images.append(
                {
                    "url": str(getattr(img, "download_url", None) or getattr(img, "img_url", "") or ""),
                    "filename_without_suffix": str(
                        getattr(img, "filename_without_suffix", None)
                        or getattr(img, "img_file_name", None)
                        or os.path.splitext(str(page_arr[i]))[0]
                    ),
                    "aid": str(getattr(img, "aid", None) or photo_id),
                    "scramble_id": str(getattr(img, "scramble_id", None) or scramble_id),
                }
            )
        return images

    for idx, img in enumerate(list(getattr(photo_detail, "images", None) or []), start=1):
        if isinstance(img, dict):
            url = str(img.get("download_url") or img.get("url") or img.get("img_url") or "")
            fname = str(img.get("filename_without_suffix") or f"{idx:05d}")
            aid_v = str(img.get("aid") or photo_id)
            sid_v = str(img.get("scramble_id") or scramble_id)
        else:
            url = str(getattr(img, "download_url", None) or getattr(img, "img_url", "") or "")
            fname = str(getattr(img, "filename_without_suffix", None) or getattr(img, "img_file_name", None) or f"{idx:05d}")
            aid_v = str(getattr(img, "aid", None) or photo_id)
            sid_v = str(getattr(img, "scramble_id", None) or scramble_id)
        images.append({"url": url, "filename_without_suffix": fname, "aid": aid_v, "scramble_id": sid_v})
    return images


def _can_fast_skip_chapter(
    *,
    mode: str,
    has_temp: bool,
    is_multi_chapter: bool,
    existing_pages: dict[int, str],
    prev_ch: dict[str, Any] | None,
    local_state: dict[str, Any] | None,
) -> bool:
    if mode != "update" or has_temp:
        return False
    if isinstance(prev_ch, dict) and bool(prev_ch.get("completed")):
        prev_cnt = int(prev_ch.get("page_count") or 0)
        if prev_cnt > 0 and len(existing_pages) >= prev_cnt:
            return True
    if not is_multi_chapter and isinstance(local_state, dict) and bool(local_state.get("download_completed")):
        local_total = int(local_state.get("total_pages") or 0)
        if local_total > 0 and len(existing_pages) >= local_total:
            return True
    return False


async def _download_page_with_retry(
    *,
    adapter: JmClientAdapter,
    decoder: JmImageDecoder,
    img_desc: dict[str, str],
    abs_target_dir: str,
    stem: str,
    image_format: str,
    webp_quality: int,
    gif_to_mp4: bool,
    page_retries: int,
    stop_event: asyncio.Event,
) -> tuple[ImageDecodeResult | None, Exception | None]:
    """下载单页原图、魔数校验、解混淆/GIF 转 MP4，仅对坏包与可重试异常重试。"""
    last_err: Exception | None = None
    for attempt in range(page_retries + 1):
        if stop_event.is_set():
            raise asyncio.CancelledError("收到 STOP 信号")
        try:
            raw_bytes = await adapter.download_image_bytes(img_desc["url"])
            saved = await decoder.process_and_save_image(
                raw_bytes,
                output_dir=abs_target_dir,
                stem=stem,
                filename_without_suffix=img_desc["filename_without_suffix"],
                aid=img_desc["aid"],
                scramble_id=img_desc["scramble_id"],
                image_format=image_format,
                webp_quality=webp_quality,
                gif_to_mp4=gif_to_mp4,
            )
            return saved, None
        except asyncio.CancelledError:
            raise
        except InvalidImageDataError as exc:
            last_err = exc
            if attempt < page_retries:
                await asyncio.sleep(min(2.0, 0.4 * (attempt + 1)))
                continue
            return None, last_err
        except (JmNotFoundError, JmAuthError) as exc:
            return None, exc
        except (JmClientError, RuntimeError) as exc:
            last_err = exc
            if isinstance(exc, JmClientError) and exc.retryable and attempt < page_retries:
                await asyncio.sleep(min(3.0, 0.5 * (attempt + 1)))
                continue
            return None, last_err
        except Exception as exc:
            return None, exc
    return None, last_err


async def download_single_album(
    *,
    spider: Any,
    adapter: JmClientAdapter,
    decoder: JmImageDecoder,
    album_id: str,
    fid: str,
    fav_name: str,
    fav_dir: str,
    is_local: bool,
    local_state: dict[str, Any] | None,
    disk_index: dict[str, tuple[str, str]],
    mode: str,
    stop_event: asyncio.Event,
    emit_fn: Callable[[str, dict[str, Any]], None],
    creator_handle: str | None = None,
    creator_display_name: str | None = None,
    creator_group_type: str | None = None,
    disk_locations: dict[str, list[tuple[str, str]]] | None = None,
    on_payload_ready: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """下载或增量追更单部 JMComic 本子（单话 2 级 / 多话 3 级目录）。"""
    aid = str(album_id).strip()
    blacklisted = get_spider_blacklisted_ids(
        spider, db_path=spider.db_path, source="jmcomic", include_trashed=False
    )
    if aid in blacklisted:
        logger.info("JMComic", "schedule", f"跳过已拉黑本子 #{aid}")
        return {"album_id": aid, "completed": False, "downloaded": 0, "skipped": 0, "failed": 0, "chapters": []}
    if stop_event.is_set():
        raise asyncio.CancelledError("收到 STOP 信号")

    spider.active_target = f"JM{aid}"
    spider.current_page_num = 0

    try:
        album_detail = await adapter.get_album_detail(aid)
    except (JmNotFoundError, JmAuthError, JmClientError) as exc:
        level_fn = logger.error if isinstance(exc, JmAuthError) else logger.warning
        level_fn("JMComic", "album", f"获取本子 #{aid} 详情失败: {redact_secrets(exc, spider.cfg)}")
        spider.stats["failed"] += 1
        return {"album_id": aid, "completed": False, "downloaded": 0, "skipped": 0, "failed": 1, "chapters": []}

    title = str(getattr(album_detail, "name", "") or "").strip() or f"JM{aid}"
    description = str(getattr(album_detail, "description", "") or "").strip()
    authors = list(getattr(album_detail, "authors", None) or [])
    works = list(getattr(album_detail, "works", None) or [])
    actors = list(getattr(album_detail, "actors", None) or [])
    tags = list(getattr(album_detail, "tags", None) or [])
    likes = getattr(album_detail, "likes", 0)
    views = getattr(album_detail, "views", 0)
    comment_count = getattr(album_detail, "comment_count", 0)
    pub_date = str(getattr(album_detail, "pub_date", "") or "").strip()
    update_date = str(getattr(album_detail, "update_date", "") or "").strip()

    episodes = _parse_episodes(album_detail, aid, title)
    is_multi_chapter = len(episodes) >= 2

    album_dir_name = ""
    norm_fav_dir = os.path.normcase(fav_dir)
    if isinstance(disk_locations, dict):
        for loc_dir, loc_album_dir in disk_locations.get(aid) or []:
            if os.path.normcase(loc_dir) == norm_fav_dir:
                album_dir_name = loc_album_dir
                break
    if not album_dir_name and aid in disk_index and os.path.normcase(disk_index[aid][0]) == norm_fav_dir:
        album_dir_name = disk_index[aid][1]
    elif (
        not album_dir_name
        and local_state
        and os.path.normcase(str(local_state.get("fav_dir") or "")) == norm_fav_dir
        and local_state.get("album_dir_name")
    ):
        cand = str(local_state["album_dir_name"])
        if os.path.isdir(os.path.join(spider.library_path, fav_dir, cand)):
            album_dir_name = cand
    if not album_dir_name:
        album_dir_name = format_album_dir(title, aid)

    abs_album_dir = os.path.join(spider.library_path, fav_dir, album_dir_name)
    os.makedirs(abs_album_dir, exist_ok=True)
    if isinstance(disk_locations, dict):
        locs = disk_locations.setdefault(aid, [])
        if (fav_dir, album_dir_name) not in locs:
            locs.append((fav_dir, album_dir_name))
    # 避免多副本共存时用作者目录单值覆写已有的账号收藏夹索引
    if (
        aid not in disk_index
        or os.path.normcase(disk_index[aid][0]) == norm_fav_dir
        or (disk_index[aid][0] == LOCAL_FAV_DIR_NAME and fav_dir != LOCAL_FAV_DIR_NAME and creator_group_type != "author")
    ):
        disk_index[aid] = (fav_dir, album_dir_name)

    prev_chapters: list[dict[str, Any]] = list(local_state.get("chapters") or []) if isinstance(local_state, dict) else []
    if is_multi_chapter:
        first_seq, first_pid, first_title = episodes[0]
        first_ch_dir = _resolve_existing_chapter_dir(abs_album_dir, first_seq, first_pid, first_title, prev_chapters)
        _upgrade_single_to_multi_chapter_dir(abs_album_dir, first_ch_dir)

    crawler_cfg = spider.cfg.get("crawler") if isinstance(spider.cfg.get("crawler"), dict) else {}
    image_format = str(crawler_cfg.get("image_format") or "webp").strip().lower()
    webp_quality = max(60, min(100, int(crawler_cfg.get("webp_quality") or 95)))
    gif_to_mp4 = bool(crawler_cfg.get("gif_to_mp4", True))
    img_conc = max(1, min(16, int(crawler_cfg.get("image_concurrency") or 4)))
    page_retries = max(1, min(3, int((spider.cfg.get("network") or {}).get("retry_times") or 3)))

    fav_handle = str(creator_handle or "").strip() or fav_creator_handle(fid, is_local=is_local)
    all_media_entries: list[dict[str, Any]] = []
    chapters_meta: list[dict[str, Any]] = []
    album_downloaded = album_skipped = album_failed = expected_total_pages = 0
    stats_counted = False
    last_payload: dict[str, Any] | None = None
    work_title, work_tags, title_translated = title, list(tags), False
    translate_title_enabled = bool(crawler_cfg.get("translate_title_to_zh", False))

    async def _maybe_translate_title() -> None:
        nonlocal work_title, work_tags, title_translated
        if title_translated or not translate_title_enabled or not all_media_entries:
            return
        title_translated = True
        tr = await translate_and_extract_title(title, spider.cfg.get("llm"), cache_path=_TITLE_CACHE_PATH, fallback_title=title)
        work_title = tr.title or title
        if tr.jp_tag and tr.jp_tag.lower() not in {str(t).strip().lower() for t in work_tags}:
            work_tags.append(tr.jp_tag)

    def _flush_works_batch(*, completed: bool) -> None:
        nonlocal stats_counted, last_payload
        if not all_media_entries:
            return
        if not stats_counted:
            spider.stats["tweets"] += 1
            spider.stats["tags"] += len(authors) + len(works) + len(actors) + len(work_tags)
            stats_counted = True
        payload = build_album_work_payload(
            album_id=aid,
            title=work_title,
            description=description,
            authors=authors,
            works=works,
            actors=actors,
            tags=work_tags,
            likes=likes,
            views=views,
            comment_count=comment_count,
            pub_date=pub_date,
            update_date=update_date,
            fid=fid,
            fav_name=fav_name,
            fav_dir=fav_dir,
            album_dir_name=album_dir_name,
            library_path=spider.library_path,
            media_files=list(all_media_entries),
            chapters=list(chapters_meta) if is_multi_chapter else [],
            episode_count=len(episodes),
            total_pages=max(expected_total_pages, len(all_media_entries)),
            download_completed=completed,
            is_local=is_local,
            creator_handle=fav_handle,
            creator_display_name=creator_display_name,
            creator_group_type=creator_group_type,
        )
        last_payload = payload
        if completed and on_payload_ready is not None:
            try:
                on_payload_ready(payload)
            except Exception:
                pass
        emit_fn("works_batch", {"items": [payload]})

    def _append_chapter_results(ch_results: dict[int, dict[str, Any]]) -> None:
        for pnum in sorted(ch_results.keys()):
            entry = dict(ch_results[pnum])
            entry["media_index"] = len(all_media_entries)
            all_media_entries.append(entry)

    try:
        for seq_idx, photo_id, ch_title in episodes:
            if stop_event.is_set():
                raise asyncio.CancelledError("收到 STOP 信号")

            ch_dir_name = (
                _resolve_existing_chapter_dir(abs_album_dir, seq_idx, photo_id, ch_title, prev_chapters)
                if is_multi_chapter
                else ""
            )
            abs_target_dir = os.path.join(abs_album_dir, ch_dir_name) if ch_dir_name else abs_album_dir
            rel_dir = f"{fav_dir}/{album_dir_name}/{ch_dir_name}" if ch_dir_name else f"{fav_dir}/{album_dir_name}"
            os.makedirs(abs_target_dir, exist_ok=True)

            existing_pages, has_temp = scan_existing_pages(abs_target_dir)
            if has_temp:
                cleanup_temp_artifacts(abs_target_dir)

            prev_ch = _find_prev_chapter_meta(prev_chapters, photo_id=photo_id, seq_idx=seq_idx, dir_name=ch_dir_name)
            if _can_fast_skip_chapter(
                mode=mode,
                has_temp=has_temp,
                is_multi_chapter=is_multi_chapter,
                existing_pages=existing_pages,
                prev_ch=prev_ch,
                local_state=local_state,
            ):
                sorted_pnums = sorted(existing_pages.keys())
                for pnum in sorted_pnums:
                    fp = existing_pages[pnum]
                    rel_p = f"{rel_dir}/{os.path.basename(fp)}"
                    all_media_entries.append(_make_media_entry(len(all_media_entries), rel_p, "", int(os.path.getsize(fp))))
                spider.stats["skipped"] += len(sorted_pnums)
                album_skipped += len(sorted_pnums)
                expected_total_pages += len(sorted_pnums)
                chapters_meta.append(
                    {"index": seq_idx, "photo_id": photo_id, "title": ch_title, "dir_name": ch_dir_name, "page_count": len(sorted_pnums), "completed": True}
                )
                continue

            await adapter.pace_api()
            try:
                photo_detail = await adapter.get_photo_detail(photo_id, fetch_album=False, fetch_scramble_id=True)
            except JmClientError as exc:
                logger.warning("JMComic", "chapter", f"本子 #{aid} 第 {seq_idx} 话 ({photo_id}) 获取失败: {redact_secrets(exc, spider.cfg)}")
                album_failed += 1
                spider.stats["failed"] += 1
                chapters_meta.append(
                    {"index": seq_idx, "photo_id": photo_id, "title": ch_title, "dir_name": ch_dir_name, "page_count": len(existing_pages), "completed": False}
                )
                continue

            images = _extract_photo_images(photo_detail)
            total_ch_pages = len(images)
            expected_total_pages += total_ch_pages
            if total_ch_pages == 0:
                logger.warning("JMComic", "chapter", f"本子 #{aid} 第 {seq_idx} 话 ({photo_id}) 无可下载图片")
                album_failed += 1
                spider.stats["failed"] += 1
                chapters_meta.append(
                    {"index": seq_idx, "photo_id": photo_id, "title": ch_title, "dir_name": ch_dir_name, "page_count": 0, "completed": False}
                )
                continue

            pad_width = max(3, len(str(total_ch_pages)))
            sem = asyncio.Semaphore(img_conc)
            ch_results: dict[int, dict[str, Any]] = {}
            ch_failed = 0
            chapter_media_offset = len(all_media_entries)

            async def _fetch_one_page(pnum: int, img_desc: dict[str, str]) -> None:
                nonlocal ch_failed, album_downloaded, album_skipped, album_failed
                if stop_event.is_set():
                    raise asyncio.CancelledError("收到 STOP 信号")
                if pnum in existing_pages:
                    fp = existing_pages[pnum]
                    rel_p = f"{rel_dir}/{os.path.basename(fp)}"
                    ch_results[pnum] = _make_media_entry(0, rel_p, img_desc["url"], int(os.path.getsize(fp)))
                    spider.stats["skipped"] += 1
                    album_skipped += 1
                    return

                stem = f"{pnum:0{pad_width}d}"
                async with sem:
                    saved, last_err = await _download_page_with_retry(
                        adapter=adapter,
                        decoder=decoder,
                        img_desc=img_desc,
                        abs_target_dir=abs_target_dir,
                        stem=stem,
                        image_format=image_format,
                        webp_quality=webp_quality,
                        gif_to_mp4=gif_to_mp4,
                        page_retries=page_retries,
                        stop_event=stop_event,
                    )
                    if saved is not None and os.path.isfile(saved.path) and saved.file_size > 0:
                        rel_p = f"{rel_dir}/{os.path.basename(saved.path)}"
                        spider.stats["downloaded"] += 1
                        spider.stats["bytes"] += saved.file_size
                        spider.current_page_num = pnum
                        album_downloaded += 1
                        ch_results[pnum] = _make_media_entry(
                            0, rel_p, img_desc["url"], saved.file_size,
                            media_type=saved.media_type, width=saved.width, height=saved.height,
                        )
                        emit_fn(
                            "file_saved",
                            {
                                "source": "jmcomic",
                                "creator_handle": fav_handle,
                                "work_id": aid,
                                "media_index": chapter_media_offset + (pnum - 1),
                                "rel_path": rel_p,
                                "library_root": spider.library_path,
                                "file_size": saved.file_size,
                            },
                        )
                        logger.info("JMComic", "save", f"已保存 {rel_p} ({saved.file_size / 1024:.1f} KB)")
                    else:
                        ch_failed += 1
                        album_failed += 1
                        spider.stats["failed"] += 1
                        logger.warning(
                            "JMComic", "download",
                            f"本子 #{aid} 第 {seq_idx} 话 P{pnum} 失败: {redact_secrets(last_err or '未知错误', spider.cfg)}",
                        )

            tasks = [asyncio.create_task(_fetch_one_page(idx, desc)) for idx, desc in enumerate(images, start=1)]
            try:
                await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                cleanup_temp_artifacts(abs_target_dir)
                _append_chapter_results(ch_results)
                if ch_results:
                    chapters_meta.append(
                        {"index": seq_idx, "photo_id": photo_id, "title": ch_title, "dir_name": ch_dir_name, "page_count": len(ch_results), "completed": False}
                    )
                _flush_works_batch(completed=False)
                raise

            _append_chapter_results(ch_results)
            ch_completed = total_ch_pages > 0 and ch_failed == 0 and len(ch_results) == total_ch_pages and not stop_event.is_set()
            chapters_meta.append(
                {"index": seq_idx, "photo_id": photo_id, "title": ch_title, "dir_name": ch_dir_name, "page_count": len(ch_results), "completed": ch_completed}
            )
            if is_multi_chapter and seq_idx < len(episodes):
                await _maybe_translate_title()
                _flush_works_batch(completed=False)

    except asyncio.CancelledError:
        cleanup_temp_artifacts(abs_album_dir)
        raise

    album_completed = (
        len(chapters_meta) == len(episodes)
        and len(chapters_meta) > 0
        and all(bool(c.get("completed")) for c in chapters_meta)
        and album_failed == 0
        and len(all_media_entries) > 0
        and not stop_event.is_set()
    )
    await _maybe_translate_title()
    _flush_works_batch(completed=album_completed)

    return {
        "album_id": aid,
        "completed": album_completed,
        "downloaded": album_downloaded,
        "skipped": album_skipped,
        "failed": album_failed,
        "chapters": chapters_meta,
        "fav_dir": fav_dir,
        "album_dir_name": album_dir_name,
        "payload": last_payload,
        "first_chapter_dir": str(chapters_meta[0].get("dir_name") or "") if is_multi_chapter and chapters_meta else "",
    }
