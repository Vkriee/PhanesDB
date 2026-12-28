"""批量作品入库的标签规范化、媒体文件写入与标签映射辅助 (core/db/ingest_helpers.py)。"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from ..media_probe import classify_media_ext, probe_media_file
from .helpers import resolve_tag_translation


def _normalize_item_tags(raw_tags: Any) -> list[dict[str, str]]:
    norm_tags: list[dict[str, str]] = []
    seen_tag_keys: set[tuple[str, str]] = set()
    for rt in raw_tags or []:
        if isinstance(rt, str):
            t_name = rt.lstrip("#").strip()
            t_trans = resolve_tag_translation(t_name)
            t_ns = "hashtag"
        elif isinstance(rt, dict):
            t_name = str(rt.get("name") or "").lstrip("#").strip()
            t_trans = resolve_tag_translation(t_name, str(rt.get("translated_name") or ""))
            t_ns = str(rt.get("namespace") or "hashtag")
        else:
            continue
        if not t_name:
            continue
        tkey = (t_ns, t_name.lower())
        if tkey not in seen_tag_keys:
            seen_tag_keys.add(tkey)
            norm_tags.append({"name": t_name, "translated_name": t_trans, "namespace": t_ns})
    return norm_tags


def _merge_work_tags_json(
    conn: sqlite3.Connection,
    wid: int,
    norm_tags: list[dict[str, str]],
    default_tags_json: str,
) -> str:
    if not norm_tags:
        return default_tags_json
    ex_trow = conn.execute("SELECT tags_json FROM works WHERE id = ?", (wid,)).fetchone()
    if not ex_trow or not ex_trow["tags_json"]:
        return default_tags_json
    try:
        ex_list = json.loads(ex_trow["tags_json"] or "[]")
        if not isinstance(ex_list, list) or not ex_list:
            return default_tags_json
        merged_map: dict[tuple[str, str], dict[str, str]] = {}
        order_keys: list[tuple[str, str]] = []
        for src_list in (ex_list, norm_tags):
            for tg in src_list:
                if not isinstance(tg, dict):
                    continue
                tn = str(tg.get("name") or "").lstrip("#").strip()
                if not tn:
                    continue
                tns = str(tg.get("namespace") or "hashtag")
                ttr = str(tg.get("translated_name") or "").strip()
                tk = (tns, tn.lower())
                if tk not in merged_map:
                    merged_map[tk] = {"name": tn, "translated_name": ttr, "namespace": tns}
                    order_keys.append(tk)
                elif ttr:
                    cur_tr = merged_map[tk]["translated_name"]
                    segs = [s.strip() for s in cur_tr.split("/") if s.strip()]
                    seen_s = {s.lower() for s in segs}
                    for cand in ttr.split("/"):
                        cs = cand.strip()
                        if cs and cs.lower() not in seen_s:
                            segs.append(cs)
                            seen_s.add(cs.lower())
                    merged_map[tk]["translated_name"] = " / ".join(segs)
        if order_keys:
            return json.dumps([merged_map[k] for k in order_keys], ensure_ascii=False)
    except Exception:
        pass
    return default_tags_json


def _upsert_work_media_files(
    conn: sqlite3.Connection,
    primary_wid: int,
    all_matching_ids: list[int],
    medias_list: list[dict[str, Any]],
    lib_root_val: str,
    now_ts: int,
) -> None:
    for m_item in medias_list:
        m_idx = int(m_item.get("media_index") or 0)
        m_rel = str(m_item.get("rel_path") or "").replace("\\", "/")
        if not m_rel:
            continue
        m_url = str(m_item.get("original_url") or "")
        ext_type = classify_media_ext(m_rel)
        m_type = "video" if ext_type == "video" else str(m_item.get("media_type") or ext_type or "image")
        m_w = int(m_item.get("width") or 0)
        m_h = int(m_item.get("height") or 0)
        m_dur = int(m_item.get("duration_ms") or 0)
        m_br = int(m_item.get("bitrate") or 0)
        m_sz = int(m_item.get("file_size") or 0)
        m_alt = str(m_item.get("alt_text") or "")

        full_disk_path = os.path.join(lib_root_val, m_rel.replace("/", os.sep)) if lib_root_val else ""
        if full_disk_path and os.path.isfile(full_disk_path):
            try:
                st = os.stat(full_disk_path)
                if m_sz <= 0:
                    m_sz = int(st.st_size)
                m_mtime = int(st.st_mtime)
                if m_w <= 0 or m_h <= 0:
                    pr = probe_media_file(full_disk_path, m_type, m_sz)
                    m_w, m_h = pr.width, pr.height
                    if m_dur <= 0:
                        m_dur = pr.duration_ms
            except OSError:
                m_mtime = now_ts
        else:
            m_mtime = now_ts

        em_row = conn.execute(
            "SELECT id FROM media_files WHERE work_id = ? AND media_index = ?",
            (primary_wid, m_idx),
        ).fetchone()
        if em_row is None:
            conn.execute(
                """
                INSERT INTO media_files(
                    work_id, media_index, rel_path, original_url,
                    media_type, width, height, duration_ms, bitrate,
                    file_size, file_mtime, alt_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    primary_wid, m_idx, m_rel, m_url,
                    m_type, m_w or 1000, m_h or 1000, m_dur, m_br,
                    m_sz, m_mtime, m_alt,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE media_files
                SET rel_path = ?,
                    original_url = CASE WHEN ? != '' THEN ? ELSE original_url END,
                    media_type = ?,
                    width = CASE WHEN ? > 0 THEN ? ELSE width END,
                    height = CASE WHEN ? > 0 THEN ? ELSE height END,
                    duration_ms = CASE WHEN ? > 0 THEN ? ELSE duration_ms END,
                    bitrate = CASE WHEN ? > 0 THEN ? ELSE bitrate END,
                    file_size = CASE WHEN ? > 0 THEN ? ELSE file_size END,
                    alt_text = CASE WHEN ? != '' THEN ? ELSE alt_text END
                WHERE id = ?
                """,
                (
                    m_rel,
                    m_url, m_url,
                    m_type,
                    m_w, m_w,
                    m_h, m_h,
                    m_dur, m_dur,
                    m_br, m_br,
                    m_sz, m_sz,
                    m_alt, m_alt,
                    int(em_row["id"]),
                ),
            )

        # 同步把 alt_text / original_url / duration_ms 回填至其它归档目录下同作品同序号的媒体记录
        if len(all_matching_ids) > 1 and (m_alt or m_url or m_dur > 0):
            for sib_wid in all_matching_ids:
                if sib_wid == primary_wid:
                    continue
                conn.execute(
                    """
                    UPDATE media_files
                    SET original_url = CASE WHEN ? != '' THEN ? ELSE original_url END,
                        duration_ms = CASE WHEN ? > 0 THEN ? ELSE duration_ms END,
                        bitrate = CASE WHEN ? > 0 THEN ? ELSE bitrate END,
                        alt_text = CASE WHEN ? != '' THEN ? ELSE alt_text END
                    WHERE work_id = ? AND media_index = ?
                    """,
                    (m_url, m_url, m_dur, m_dur, m_br, m_br, m_alt, m_alt, sib_wid, m_idx),
                )


def _upsert_work_tags(
    conn: sqlite3.Connection,
    all_matching_ids: list[int],
    norm_tags: list[dict[str, str]],
) -> int:
    if not norm_tags:
        return 0
    upserted_tags = 0
    tag_ids: list[int] = []
    for nt in norm_tags:
        trow = conn.execute(
            "SELECT id, translated_name FROM tags WHERE namespace = ? AND name = ?",
            (nt["namespace"], nt["name"]),
        ).fetchone()
        if trow is None:
            tcur = conn.execute(
                "INSERT INTO tags(name, translated_name, namespace) VALUES (?, ?, ?)",
                (nt["name"], nt["translated_name"], nt["namespace"]),
            )
            tag_ids.append(int(tcur.lastrowid))
            upserted_tags += 1
        else:
            tid = int(trow["id"])
            if nt["translated_name"]:
                existing_tr = str(trow["translated_name"] or "").strip()
                if not existing_tr:
                    conn.execute(
                        "UPDATE tags SET translated_name = ? WHERE id = ?",
                        (nt["translated_name"], tid),
                    )
                else:
                    parts = [p.strip() for p in existing_tr.split("/") if p.strip()]
                    seen_tr = {p.lower() for p in parts}
                    added = False
                    for cand in nt["translated_name"].split("/"):
                        cs = cand.strip()
                        if cs and cs.lower() not in seen_tr:
                            parts.append(cs)
                            seen_tr.add(cs.lower())
                            added = True
                    if added:
                        conn.execute(
                            "UPDATE tags SET translated_name = ? WHERE id = ?",
                            (" / ".join(parts), tid),
                        )
            tag_ids.append(tid)

    for wid in all_matching_ids:
        for tid in tag_ids:
            conn.execute(
                "INSERT OR IGNORE INTO work_tags(work_id, tag_id) VALUES (?, ?)",
                (wid, tid),
            )
    return upserted_tags


def resolve_inherited_favorite(
    conn: sqlite3.Connection,
    source: str,
    work_id: str,
) -> tuple[int, int]:
    """从同 (source, work_id) 未删活跃行继承收藏状态（命中部分索引 idx_works_source_fav）。"""
    fav_row = conn.execute(
        "SELECT MAX(is_favorite) AS fav, MAX(favorited_at) AS fav_at "
        "FROM works WHERE source = ? AND work_id = ? AND is_favorite = 1 AND trashed_at = 0",
        (source, work_id),
    ).fetchone()
    inh_fav = int(fav_row["fav"] or 0) if fav_row else 0
    inh_fav_at = int(fav_row["fav_at"] or 0) if (fav_row and inh_fav) else 0
    return inh_fav, inh_fav_at
