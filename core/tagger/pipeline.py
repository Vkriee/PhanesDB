# @role: 文件夹级 WD14 打标、分级与人脸检测增量编排器
"""文件夹级低扰动 AI 打标编排流水线（WD14 标签 + 分级下限 + 自适应补扫 + 可选人脸）。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import sqlite3
import time
from typing import Any, Callable

from ..db.ai_tag_failures import record_media_ai_errors_batch
from ..db.ai_tag_ops import (
    DEFAULT_STORE_THRESHOLDS, resolve_ai_tag_thresholds, sync_works_fts_batch, upsert_media_ai_batch,
)
from ..db.capabilities import load_manifest_capabilities
from ..db.database import MediaDatabase
from ..tag_dict import default_tag_dict
from .engines.rating import RATING_SEVERITY, decide_rating
from .gallery_strategy import (
    VALID_GALLERY_SAMPLING, aggregate_wd14_tags_for_work, evaluate_work_rating_floor,
    max_rating_level, merge_origin_tags, normalize_gallery_sampling, parse_json_dict,
    select_adaptive_followup_pages, select_work_media_for_tagging, should_run_adaptive_round2,
)
from .models import get_model_profile
from .worker_client import TaggerWorkerClient, WorkerProcessError

_log = logging.getLogger(__name__)

MAX_WORK_TAGS_STORED = 60
DEFAULT_BATCH_SIZE = 4
VIDEO_BATCH_SIZE = 4
VIDEO_MAX_MODE_BATCH_SIZE = 8
MAX_MODE_BATCH_SIZE = 32
DEFAULT_FTS_FLUSH_BATCHES = 4
_ADAPTIVE_ROUND2_EXTRA_K = 8
_R18_SEVERITY = RATING_SEVERITY["r18"]

__all__ = [
    "DEFAULT_BATCH_SIZE", "MAX_WORK_TAGS_STORED", "VALID_GALLERY_SAMPLING", "VIDEO_BATCH_SIZE",
    "VIDEO_MAX_MODE_BATCH_SIZE",
    "PipelineProgress", "PipelineResult", "TaggingJobOptions",
    "run_folder_tagging_pipeline", "select_work_media_for_tagging",
]


@dataclass
class TaggingJobOptions:
    """单次文件夹或全库/指定作品打标任务的参数契约。"""

    source: str = ""
    creator_id: int | None = None
    work_ids: list[int] | None = None
    enable_wd14: bool = True
    enable_rating: bool = True
    enable_face_extract: bool = False
    gallery_sampling: str = "adaptive"
    sample_k: int | None = None
    include_video_keyframes: bool = True
    force_recompute: bool = False
    batch_size: int | None = None
    fts_flush_every_batches: int = DEFAULT_FTS_FLUSH_BATCHES

    def __post_init__(self) -> None:
        self.source = str(self.source or "").strip().lower()
        if self.creator_id is not None:
            self.creator_id = int(self.creator_id)
            if self.creator_id <= 0:
                raise ValueError("TaggingJobOptions.creator_id 必须为正整数（全库模式请显式传 None）")
            if not self.source:
                raise ValueError("TaggingJobOptions.source 不能为空（禁止无作用域全库打标）")
        if self.work_ids is not None:
            self.work_ids = sorted({int(w) for w in self.work_ids if int(w) > 0})
        raw_sampling = str(self.gallery_sampling or "adaptive").strip().lower()
        if raw_sampling not in VALID_GALLERY_SAMPLING:
            raise ValueError(f"不支持的 gallery_sampling: {raw_sampling}")
        self.gallery_sampling = normalize_gallery_sampling(raw_sampling)
        if self.sample_k is not None:
            self.sample_k = max(1, min(64, int(self.sample_k)))
        if self.batch_size is not None:
            self.batch_size = max(1, min(32, int(self.batch_size)))
        self.fts_flush_every_batches = max(1, int(self.fts_flush_every_batches or DEFAULT_FTS_FLUSH_BATCHES))

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source, "creator_id": self.creator_id,
            "work_ids": list(self.work_ids) if self.work_ids is not None else None,
            "enable_wd14": bool(self.enable_wd14), "enable_rating": bool(self.enable_rating),
            "enable_face_extract": bool(self.enable_face_extract),
            "gallery_sampling": self.gallery_sampling, "sample_k": self.sample_k,
            "include_video_keyframes": bool(self.include_video_keyframes),
            "force_recompute": bool(self.force_recompute), "batch_size": self.batch_size,
        }


@dataclass
class _CandidateMedia:
    media_id: int
    work_id: int
    media_index: int
    media_type: str
    path: str
    fallback_thumb_path: str | None
    need_wd: bool = False
    need_rating: bool = False
    need_face: bool = False
    prev_wd_model: str = ""
    prev_wd14_rating: dict[str, float] = field(default_factory=dict)
    prev_rating_level: str = ""


@dataclass
class _LoadPlan:
    pending: list[_CandidateMedia]
    total_works: int
    skipped_media: int
    is_gallery: bool
    rating_floors: dict[int, str]
    all_work_rows: dict[int, list[dict[str, Any]]]
    work_covers: dict[int, tuple[str, str]]
    state_by_mid: dict[int, dict[str, Any]]


@dataclass
class PipelineProgress:
    """单批次完成后透传给调度器的进度快照。"""

    total_works: int
    processed_works: int
    total_media: int
    processed_media: int
    skipped_media: int
    failed_media: int
    batch_updated_work_ids: list[int] = field(default_factory=list)


@dataclass
class PipelineResult:
    """整次文件夹打标流水线的终态汇总。"""

    source: str
    creator_id: int | None = None
    total_works: int = 0
    processed_works: int = 0
    total_media: int = 0
    processed_media: int = 0
    skipped_media: int = 0
    failed_media: int = 0
    updated_work_ids: list[int] = field(default_factory=list)
    cancelled: bool = False
    errors: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


def _resolve_source_caps(db: Any, source: str) -> Any:
    getter = getattr(db, "get_capabilities", None)
    if callable(getter):
        try:
            caps = getter(source or None)
            if caps is not None:
                return caps
        except Exception:
            pass
    caps_attr = getattr(db, "capabilities", None)
    if caps_attr is not None:
        return caps_attr
    return load_manifest_capabilities(source) if source else None


def _build_candidate(
    db: MediaDatabase, mr: dict[str, Any], st: dict[str, Any], work_covers: dict[int, tuple[str, str]],
    *, need_wd: bool, need_rating: bool, need_face: bool,
) -> _CandidateMedia:
    wid = int(mr["work_id"])
    rel_path = str(mr.get("rel_path") or "")
    cover_rel, cover_type = work_covers.get(wid, ("", ""))
    return _CandidateMedia(
        media_id=int(mr["id"]), work_id=wid, media_index=int(mr.get("media_index") or 0),
        media_type=str(mr.get("media_type") or "image").lower(),
        path=db._join_library_path(rel_path) if rel_path else "",
        fallback_thumb_path=(db._join_library_path(cover_rel) if (cover_rel and cover_type != "video") else None),
        need_wd=need_wd, need_rating=need_rating, need_face=need_face,
        prev_wd_model=str(st.get("wd_model") or "").strip(),
        prev_wd14_rating={str(k): float(v) for k, v in parse_json_dict(st.get("wd14_rating_json")).items()},
        prev_rating_level=str(st.get("rating_level") or "").strip().lower(),
    )


def _load_candidates(
    db: MediaDatabase, options: TaggingJobOptions, *, active_wd_model: str, active_face_model: str,
    effective_source: str = "", tag_zh_resolver: Callable[[str, str], str] | None = None,
) -> _LoadPlan:
    """加载候选媒体、模型版本增量待办与作品分级下限快照。"""
    conn = db._get_conn()
    params: list[Any] = []
    sql = "SELECT id, cover_rel_path, cover_type, tags_json, extra_metadata_json FROM works WHERE trashed_at = 0"
    if options.creator_id is not None:
        sql += " AND creator_id = ?"
        params.append(int(options.creator_id))
    if options.work_ids is not None:
        if not options.work_ids:
            return _LoadPlan([], 0, 0, False, {}, {}, {}, {})
        sql += " AND id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(options.work_ids))
    work_rows = conn.execute(sql + " ORDER BY id ASC", params).fetchall()
    if not work_rows:
        return _LoadPlan([], 0, 0, False, {}, {}, {}, {})

    work_ids = [int(r["id"]) for r in work_rows]
    wids_json = json.dumps(work_ids)
    work_covers = {int(r["id"]): (str(r["cover_rel_path"] or ""), str(r["cover_type"] or "").lower()) for r in work_rows}

    rel_tags_by_work: dict[int, list[dict[str, Any]]] = {}
    try:
        for tr in conn.execute(
            "SELECT wt.work_id, t.name, t.translated_name, t.namespace FROM work_tags wt "
            "JOIN tags t ON t.id = wt.tag_id WHERE wt.work_id IN (SELECT value FROM json_each(?))",
            (wids_json,),
        ).fetchall():
            rel_tags_by_work.setdefault(int(tr["work_id"]), []).append(dict(tr))
    except sqlite3.OperationalError:
        pass

    source_caps = _resolve_source_caps(db, effective_source or options.source)
    is_gallery = bool(getattr(source_caps, "work_as_folder", False))
    rating_floors: dict[int, str] = {}
    for wr in work_rows:
        wid = int(wr["id"])
        origin_tags = merge_origin_tags(wr["tags_json"], rel_tags_by_work.get(wid))
        floor = evaluate_work_rating_floor(
            source_caps, origin_tags, parse_json_dict(wr["extra_metadata_json"]), tag_zh_resolver=tag_zh_resolver,
        )
        if floor:
            rating_floors[wid] = floor

    by_work: dict[int, list[dict[str, Any]]] = {}
    for mr in conn.execute(
        "SELECT id, work_id, media_index, rel_path, media_type FROM media_files "
        "WHERE work_id IN (SELECT value FROM json_each(?)) ORDER BY work_id ASC, media_index ASC, id ASC",
        (wids_json,),
    ).fetchall():
        if not options.include_video_keyframes and str(mr["media_type"] or "image").strip().lower() == "video":
            continue
        by_work.setdefault(int(mr["work_id"]), []).append(dict(mr))

    sampled: list[dict[str, Any]] = []
    for wid in work_ids:
        sampled.extend(select_work_media_for_tagging(
            by_work.get(wid) or [], is_gallery=is_gallery,
            gallery_sampling=options.gallery_sampling, sample_k=options.sample_k,
        ))
    if not sampled:
        return _LoadPlan([], len(work_ids), 0, is_gallery, rating_floors, by_work, work_covers, {})

    state_map = {
        int(r["media_id"]): dict(r)
        for r in conn.execute(
            "SELECT media_id, work_id, wd_done, wd_model, wd14_rating_json, face_done, face_model, rating_level "
            "FROM media_ai_state WHERE work_id IN (SELECT value FROM json_each(?))",
            (wids_json,),
        ).fetchall()
    }
    pending: list[_CandidateMedia] = []
    skipped = 0
    for mr in sampled:
        st = state_map.get(int(mr["id"])) or {}
        need_wd = bool(options.enable_wd14) and (
            options.force_recompute or int(st.get("wd_done") or 0) == 0 or str(st.get("wd_model") or "").strip() != active_wd_model
        )
        need_face = bool(options.enable_face_extract) and (
            options.force_recompute or int(st.get("face_done") or 0) == 0 or str(st.get("face_model") or "").strip() != active_face_model
        )
        need_rating = bool(options.enable_rating) and (
            options.force_recompute or need_wd or not str(st.get("rating_level") or "").strip().lower()
        )
        if not (need_wd or need_face or need_rating):
            skipped += 1
            continue
        pending.append(_build_candidate(db, mr, st, work_covers, need_wd=need_wd, need_rating=need_rating, need_face=need_face))
    return _LoadPlan(pending, len(work_ids), skipped, is_gallery, rating_floors, by_work, work_covers, state_map)


def _filter_live_work_ids(db: MediaDatabase, work_ids: list[int]) -> set[int]:
    """落库前二次校验作品存活（排除中途删除或移入回收站的作品）。"""
    clean = sorted({int(w) for w in work_ids if int(w) > 0})
    if not clean:
        return set()
    rows = db._get_conn().execute(
        "SELECT id FROM works WHERE trashed_at = 0 AND id IN (SELECT value FROM json_each(?))", (json.dumps(clean),),
    ).fetchall()
    return {int(r[0]) for r in rows}


def _aggregate_wd14_work_tags(
    db: MediaDatabase, *, work_ids: list[int], batch_tags_by_work: dict[int, dict[int, list[dict[str, Any]]]],
    active_wd_model: str, upgrading_work_ids: set[int], is_gallery: bool = False,
) -> list[dict[str, Any]]:
    """多页作品级 WD14 标签聚合（图集保留全部标签，非图集截断至 60 条）。"""
    if not work_ids:
        return []
    _ = upgrading_work_ids
    conn, wids_json = db._get_conn(), json.dumps(work_ids)
    existing_ns = {
        (int(r["work_id"]), str(r["tag_name"] or "").strip().lower()): (
            str(r["namespace"] or "general").strip().lower() or "general", str(r["translated_name"] or "").strip(),
        )
        for r in conn.execute(
            "SELECT work_id, tag_name, namespace, translated_name FROM ai_work_tags "
            "WHERE tag_source = 'wd14' AND work_id IN (SELECT value FROM json_each(?))", (wids_json,),
        ).fetchall()
        if str(r["tag_name"] or "").strip()
    }
    db_media_tags: dict[int, list[tuple[int, str, float]]] = {}
    for r in conn.execute(
        "SELECT t.work_id, t.media_id, t.tag_name, t.score FROM ai_media_tags t "
        "JOIN media_ai_state s ON s.media_id = t.media_id "
        "WHERE t.work_id IN (SELECT value FROM json_each(?)) AND s.wd_model = ?", (wids_json, active_wd_model),
    ).fetchall():
        db_media_tags.setdefault(int(r["work_id"]), []).append((int(r["media_id"]), str(r["tag_name"] or "").strip(), float(r["score"] or 0.0)))
    out: list[dict[str, Any]] = []
    for wid in work_ids:
        out.extend(aggregate_wd14_tags_for_work(
            wid, db_media_tags.get(wid) or [], batch_tags_by_work.get(wid) or {}, existing_ns,
            is_gallery=is_gallery, max_work_tags=MAX_WORK_TAGS_STORED,
        ))
    return out


def _fetch_work_rating_state(db: MediaDatabase, work_ids: list[int]) -> tuple[dict[int, str], dict[int, set[int]]]:
    """查询指定作品在 DB 中已有的最高页分级与已打标页集合。"""
    if not work_ids:
        return {}, {}
    levels_by_work: dict[int, list[str]] = {}
    done_mids_by_work: dict[int, set[int]] = {}
    for r in db._get_conn().execute(
        "SELECT work_id, media_id, wd_done, rating_level FROM media_ai_state "
        "WHERE work_id IN (SELECT value FROM json_each(?))", (json.dumps(work_ids),),
    ).fetchall():
        wid = int(r["work_id"])
        levels_by_work.setdefault(wid, []).append(str(r["rating_level"] or ""))
        if int(r["wd_done"] or 0) == 1:
            done_mids_by_work.setdefault(wid, set()).add(int(r["media_id"]))
    return {wid: max_rating_level(lvs) for wid, lvs in levels_by_work.items()}, done_mids_by_work


async def run_folder_tagging_pipeline(
    *, db: MediaDatabase, worker_client: TaggerWorkerClient, options: TaggingJobOptions,
    ai_settings: dict[str, Any] | None = None, cancel_event: asyncio.Event | None = None,
    progress_cb: Callable[[PipelineProgress], None] | None = None,
) -> PipelineResult:
    """执行单个文件夹的增量打标流水线（支持自适应二轮补扫、分级下限、断点续跑与安全取消）。"""
    t0, cfg = time.perf_counter(), (ai_settings or {})
    effective_source = options.source or str(getattr(db, "source", "") or "").strip().lower()
    allow_live_pacing_switch = bool(cfg.get("allow_live_pacing_switch", False))
    pacing_mode = str(cfg.get("pacing_mode") or "").strip().lower() if allow_live_pacing_switch else "balanced"
    active_wd_model = str(cfg.get("active_wd_model") or "wd-eva02-large-v3").strip()
    active_face_model = str(cfg.get("active_face_model") or "buffalo_l").strip()
    questionable_as_r18 = bool(cfg.get("questionable_as_r18", False))
    tag_thresholds = resolve_ai_tag_thresholds(db, cfg.get("tag_thresholds"))
    _zh_fmt = default_tag_dict().format_translated_name
    tag_zh_resolver = lambda name, _ns="": _zh_fmt(name)
    try:
        wd_store_thresholds = dict(get_model_profile(active_wd_model).store_thresholds or DEFAULT_STORE_THRESHOLDS)
    except Exception:
        wd_store_thresholds = dict(DEFAULT_STORE_THRESHOLDS)

    plan = await asyncio.to_thread(
        _load_candidates, db, options, active_wd_model=active_wd_model, active_face_model=active_face_model,
        effective_source=effective_source, tag_zh_resolver=tag_zh_resolver,
    )
    pending, total_works, skipped_media = plan.pending, plan.total_works, plan.skipped_media
    total_media = len(pending) + skipped_media
    res = PipelineResult(
        source=effective_source, creator_id=options.creator_id,
        total_works=total_works, total_media=total_media, skipped_media=skipped_media,
    )
    if not pending:
        res.processed_works = total_works
        res.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if progress_cb is not None:
            progress_cb(PipelineProgress(total_works, total_works, total_media, 0, skipped_media, 0, []))
        return res

    pending_fts_wids: set[int] = set()
    updated_wids_all: set[int] = set()
    completed_work_ids: set[int] = set()
    r1_wd_touched_wids: set[int] = set()
    batches_since_fts, idx, total_pending = 0, 0, len(pending)

    def _cur_mode() -> str:
        if not allow_live_pacing_switch:
            return "balanced"
        return str(getattr(worker_client, "pacing_mode", None) or pacing_mode or "").strip().lower()

    async def _run_tagger_with_split(kw: dict[str, Any]) -> dict[int, dict[str, Any]]:
        wd_map: dict[int, dict[str, Any]] = {}
        raw_items = list(kw.get("items") or [])
        if not raw_items:
            return wd_map
        pending_parts: list[tuple[list[dict[str, Any]], bool]] = [(raw_items, False)]
        while pending_parts:
            part, was_split = pending_parts.pop(0)
            sub_kw = dict(kw)
            sub_kw["items"] = part
            if was_split and sub_kw.get("gpu_batch_size") is not None:
                sub_kw["gpu_batch_size"] = max(1, min(int(sub_kw["gpu_batch_size"]), len(part)))
            try:
                resp = await worker_client.run_batch_tagger(**sub_kw)
            except asyncio.CancelledError:
                raise
            except WorkerProcessError as exc:
                if exc.code != "Timeout":
                    raise
                if len(part) > 1:
                    mid = len(part) // 2
                    _log.warning("run_batch_tagger 超时（%d 张），折半拆批为 %d + %d 重试: %s", len(part), mid, len(part) - mid, exc)
                    pending_parts[0:0] = [(part[:mid], True), (part[mid:], True)]
                    continue
                bad_mid = int(part[0]["media_id"])
                _log.warning("run_batch_tagger 单张超时，安全跳过 media_id=%s: %s", bad_mid, exc)
                wd_map[bad_mid] = {"media_id": bad_mid, "ok": False, "error": f"timeout_skipped: {exc}"}
                continue
            for item_res in resp.get("results") or []:
                wd_map[int(item_res["media_id"])] = item_res
        return wd_map

    async def _fetch_rpc(chunk: list[_CandidateMedia], cur_mode: str) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
        wd_map: dict[int, dict[str, Any]] = {}
        face_map: dict[int, dict[str, Any]] = {}
        wd_t, face_t = [c for c in chunk if c.need_wd], [c for c in chunk if c.need_face]
        if wd_t:
            kw: dict[str, Any] = {
                "model_id": active_wd_model, "store_thresholds": wd_store_thresholds,
                "top_k": MAX_WORK_TAGS_STORED, "pacing_mode": cur_mode or None,
                "items": [{"media_id": c.media_id, "path": c.path, "fallback_thumb_path": c.fallback_thumb_path} for c in wd_t],
            }
            if not allow_live_pacing_switch:
                kw["lock_pacing"] = True
            elif cur_mode == "max":
                kw["gpu_batch_size"] = 16
            wd_map = await _run_tagger_with_split(kw)
        if face_t:
            f_items = [{"media_id": c.media_id, "path": c.path, "fallback_thumb_path": c.fallback_thumb_path} for c in face_t]
            face_map = {int(x["media_id"]): x for x in (await worker_client.run_batch_face(model_id=active_face_model, items=f_items)).get("results") or []}
        return wd_map, face_map

    async def _process_and_commit(
        batch: list[_CandidateMedia], wd_by_mid: dict[int, dict[str, Any]], face_by_mid: dict[int, dict[str, Any]],
    ) -> tuple[list[int], set[int], str]:
        batch_wids = sorted({c.work_id for c in batch})
        live_wids = await asyncio.to_thread(_filter_live_work_ids, db, batch_wids)
        media_db_items: list[dict[str, Any]] = []
        failed_db_items: list[dict[str, Any]] = []
        wd_tags_by_work: dict[int, dict[int, list[dict[str, Any]]]] = {}
        wd_touched_wids: set[int] = set()
        upgrading_wids: set[int] = set()
        batch_levels: list[str] = []
        for c in batch:
            if c.work_id not in live_wids:
                res.skipped_media += 1
                continue
            item_failed, wd_failed, db_item = False, False, {"media_id": c.media_id, "work_id": c.work_id}
            wd_probs: dict[str, float] | None = dict(c.prev_wd14_rating) if c.prev_wd14_rating else None
            if c.need_wd:
                wr = wd_by_mid.get(c.media_id)
                if wr and wr.get("ok"):
                    tags = list(wr.get("tags") or [])
                    wd_probs = {str(k): float(v) for k, v in (wr.get("rating_probs") or {}).items()}
                    db_item.update({
                        "wd_done": 1, "wd_model": active_wd_model,
                        "wd_precision": "fp16" if str(wr.get("actual_precision") or "").strip().lower() == "fp16" else "fp32",
                        "wd14_rating": wd_probs, "tag_source": "wd14", "media_tags": tags,
                    })
                    wd_tags_by_work.setdefault(c.work_id, {})[c.media_id] = tags
                    wd_touched_wids.add(c.work_id)
                    if c.prev_wd_model and c.prev_wd_model != active_wd_model:
                        upgrading_wids.add(c.work_id)
                else:
                    item_failed = True
                    wd_failed = True
                    err_msg = str((wr or {}).get("error") or "tagger_missing_result")
                    res.errors.append(f"media {c.media_id} wd14: {err_msg}")
                    failed_db_items.append({"media_id": c.media_id, "work_id": c.work_id, "error": err_msg})
            if c.need_rating and wd_probs:
                decision = decide_rating(
                    wd_probs=wd_probs, questionable_as_r18=questionable_as_r18,
                    tags=db_item.get("media_tags"), tag_thresholds=tag_thresholds, tag_zh_resolver=tag_zh_resolver,
                )
                if decision.rating_level:
                    db_item["rating_level"], db_item["rating_scores"] = decision.rating_level, decision.fused_probs
                    batch_levels.append(decision.rating_level)
            if c.need_face:
                fr = face_by_mid.get(c.media_id)
                if fr and fr.get("ok"):
                    db_faces = [
                        {"face_index": int(fc.get("face_index", i)), "bbox": fc.get("bbox") or [],
                         "score": float(fc.get("score") or 0.0), "model_name": active_face_model}
                        for i, fc in enumerate(fr.get("faces") or [])
                    ]
                    db_item.update({"face_done": 1, "face_model": active_face_model, "faces": db_faces})
                else:
                    item_failed = True
                    res.errors.append(f"media {c.media_id} face: {(fr or {}).get('error') or 'face_missing_result'}")
            if len(db_item) > 2:
                media_db_items.append(db_item)
                if wd_failed:
                    res.failed_media += 1
                else:
                    res.processed_media += 1
            elif item_failed:
                res.failed_media += 1
            else:
                res.skipped_media += 1

        if failed_db_items:
            await asyncio.to_thread(
                record_media_ai_errors_batch,
                db,
                failed_db_items,
                allow_overwrite_done=True,
            )
        batch_updated_wids: list[int] = []
        if media_db_items:
            batch_floors = {w: plan.rating_floors[w] for w in batch_wids if w in plan.rating_floors}

            def _commit_batch_db() -> list[int]:
                work_tags_payload = _aggregate_wd14_work_tags(
                    db, work_ids=sorted(wd_touched_wids), batch_tags_by_work=wd_tags_by_work,
                    active_wd_model=active_wd_model, upgrading_work_ids=upgrading_wids, is_gallery=plan.is_gallery,
                ) if wd_touched_wids else None
                ret = upsert_media_ai_batch(
                    db, media_db_items, work_tags=work_tags_payload,
                    replace_tag_sources=({w: ["wd14"] for w in wd_touched_wids} or None),
                    prune_stale_media_tags=(sorted(upgrading_wids), active_wd_model) if upgrading_wids else None,
                    rating_floors=batch_floors or None,
                )
                return list(ret.get("affected_work_ids") or [])

            batch_updated_wids = await asyncio.to_thread(_commit_batch_db)
            updated_wids_all.update(batch_updated_wids)
            pending_fts_wids.update(batch_updated_wids)
        return batch_updated_wids, wd_touched_wids, max_rating_level(batch_levels)

    def _spawn_next() -> tuple[list[_CandidateMedia], asyncio.Task[Any]]:
        nonlocal idx
        cur_mode = _cur_mode()
        bs = int(options.batch_size) if options.batch_size is not None else (MAX_MODE_BATCH_SIZE if cur_mode == "max" else DEFAULT_BATCH_SIZE)
        chunk = pending[idx : idx + bs]
        if any(c.media_type == "video" for c in chunk):
            cap = VIDEO_MAX_MODE_BATCH_SIZE if cur_mode == "max" else VIDEO_BATCH_SIZE
            chunk = pending[idx : idx + min(bs, cap)]
        idx += len(chunk)
        return chunk, asyncio.create_task(_fetch_rpc(chunk, cur_mode))

    cur_task: asyncio.Task[Any] | None = None
    next_task: asyncio.Task[Any] | None = None
    cur_batch: list[_CandidateMedia] = []
    next_batch: list[_CandidateMedia] = []
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                res.cancelled = True
                break
            if cur_task is None:
                if idx >= total_pending:
                    break
                cur_batch, cur_task = _spawn_next()
            if next_task is None and _cur_mode() == "max" and idx < total_pending:
                next_batch, next_task = _spawn_next()
            batch = cur_batch
            wd_by_mid, face_by_mid = await cur_task
            cur_batch, cur_task = [], None
            if next_task is None and not (cancel_event is not None and cancel_event.is_set()) and idx < total_pending:
                next_batch, next_task = _spawn_next()
            batch_updated_wids, wd_touched, _ = await _process_and_commit(batch, wd_by_mid, face_by_mid)
            r1_wd_touched_wids.update(wd_touched)
            batches_since_fts += 1
            if pending_fts_wids and batches_since_fts >= options.fts_flush_every_batches:
                to_flush = sorted(pending_fts_wids)
                pending_fts_wids.clear()
                batches_since_fts = 0
                await asyncio.to_thread(sync_works_fts_batch, db, to_flush, tag_thresholds)
            completed_work_ids.update(c.work_id for c in batch)
            res.processed_works = min(total_works, len(completed_work_ids))
            if progress_cb is not None:
                progress_cb(PipelineProgress(total_works, res.processed_works, total_media, res.processed_media, res.skipped_media, res.failed_media, batch_updated_wids))
            cur_batch, cur_task, next_batch, next_task = next_batch, next_task, [], None
    finally:
        for _t in (cur_task, next_task):
            if _t is not None:
                if not _t.done():
                    _t.cancel()
                try:
                    await _t
                except BaseException:
                    pass

    if not res.cancelled and plan.is_gallery and options.gallery_sampling == "adaptive" and options.enable_wd14 and options.enable_rating and r1_wd_touched_wids:
        r2_wids = sorted(r1_wd_touched_wids)
        max_ratings, done_mids_map = await asyncio.to_thread(_fetch_work_rating_state, db, r2_wids)
        for wid in r2_wids:
            if cancel_event is not None and cancel_event.is_set():
                res.cancelled = True
                break
            if not should_run_adaptive_round2(max_ratings.get(wid), plan.rating_floors.get(wid)):
                continue
            for mr in select_adaptive_followup_pages(plan.all_work_rows.get(wid) or [], done_mids_map.get(wid) or set(), extra_k=_ADAPTIVE_ROUND2_EXTRA_K):
                if cancel_event is not None and cancel_event.is_set():
                    res.cancelled = True
                    break
                cand = _build_candidate(
                    db, mr, plan.state_by_mid.get(int(mr["id"])) or {}, plan.work_covers,
                    need_wd=True, need_rating=True, need_face=bool(options.enable_face_extract),
                )
                res.total_media += 1
                wd_by_mid, face_by_mid = await _fetch_rpc([cand], _cur_mode())
                batch_updated_wids, _, page_max_lv = await _process_and_commit([cand], wd_by_mid, face_by_mid)
                if progress_cb is not None:
                    progress_cb(PipelineProgress(total_works, res.processed_works, res.total_media, res.processed_media, res.skipped_media, res.failed_media, batch_updated_wids))
                if RATING_SEVERITY.get(page_max_lv, -1) >= _R18_SEVERITY:
                    break

    if pending_fts_wids:
        await asyncio.to_thread(sync_works_fts_batch, db, sorted(pending_fts_wids), tag_thresholds)
        pending_fts_wids.clear()
    res.updated_work_ids = sorted(updated_wids_all)
    if not res.cancelled:
        res.processed_works = total_works
    res.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return res
