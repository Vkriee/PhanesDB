"""历史存量媒体库 NTFS 硬链接安全去重 CLI (tools/dedup_hardlinks.py)。

定位：
- 独立运维脚本，绝不挂入 PhanesDB 冷启动路径；
- 只读扫描各插件 SQLite 分库中同 `(source, work_id, media_index)` 及 Sidecar 音频的多目录副本；
- 严格执行 6 步安全合并：候选取样 → 主副本选取 → 同盘/Inode/体积预检 → 5×64 KiB 多点抽样校验（可选 `--strict-hash` 全量 SHA-256）
  → `.deduplink.tmp` 临时硬链接 + `os.replace` 原子替换（绝不先删再连）→ 结构化报告。
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
import errno
import hashlib
import json
import os
import sqlite3
import sys
import time
from typing import Any
from urllib.parse import quote
import uuid

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from core.plugin_sdk import resolve_plugin_library_path  # noqa: E402

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB 流式分块（仅 --strict-hash 使用）
_SAMPLE_CHUNK_BYTES = 64 * 1024  # 单段抽样 64 KiB
_SAMPLE_SEGMENTS = 5  # 头 + 均匀 3 段中段 + 尾（共最多 320 KiB；≤320 KiB 文件等价全量逐字节对比）
_PROGRESS_INTERVAL_SEC = 1.5
_SIDECAR_AUDIO_EXTS = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav"})
_FAVORITE_HANDLES = frozenset({"likes", "bookmarks", "favorites", "local_favorites"})
_FAVORITE_HANDLE_PREFIXES = ("fav_", "favcat_", "collect_", "bookmarks_")


@dataclass(frozen=True)
class PluginDedupTarget:
    """单个待去重插件分库目标。"""

    plugin_id: str
    source: str
    db_path: str
    library_root: str
    favorites_subdir_name: str = ""
    supports_sidecar_audio: bool = False


@dataclass(frozen=True)
class _FileCandidate:
    """单个媒体或 Sidecar 文件的候选记录。"""

    source: str
    work_id: str
    work_row_id: int
    rel_path: str
    abs_path: str
    is_favorites: bool


@dataclass
class DedupReport:
    """存量硬链接去重结构化报告。"""

    mode: str = "dry-run"
    sources_scanned: list[str] = field(default_factory=list)
    groups_scanned: int = 0
    pairs_checked: int = 0
    already_hardlinked: int = 0
    merged_files: int = 0
    reclaimed_bytes: int = 0
    skipped_missing: int = 0
    skipped_cross_device: int = 0
    skipped_size_mismatch: int = 0
    skipped_hash_mismatch: int = 0
    skipped_locked_or_error: int = 0
    samples: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def merge_from(self, other: "DedupReport", *, sample_limit: int = 20) -> None:
        for src in other.sources_scanned:
            if src not in self.sources_scanned:
                self.sources_scanned.append(src)
        self.groups_scanned += other.groups_scanned
        self.pairs_checked += other.pairs_checked
        self.already_hardlinked += other.already_hardlinked
        self.merged_files += other.merged_files
        self.reclaimed_bytes += other.reclaimed_bytes
        self.skipped_missing += other.skipped_missing
        self.skipped_cross_device += other.skipped_cross_device
        self.skipped_size_mismatch += other.skipped_size_mismatch
        self.skipped_hash_mismatch += other.skipped_hash_mismatch
        self.skipped_locked_or_error += other.skipped_locked_or_error
        remain = max(0, sample_limit - len(self.samples))
        if remain > 0 and other.samples:
            self.samples.extend(other.samples[:remain])
        self.warnings.extend(other.warnings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "sources_scanned": list(self.sources_scanned),
            "groups_scanned": self.groups_scanned,
            "pairs_checked": self.pairs_checked,
            "already_hardlinked": self.already_hardlinked,
            "merged_files": self.merged_files,
            "reclaimed_bytes": self.reclaimed_bytes,
            "skipped_missing": self.skipped_missing,
            "skipped_cross_device": self.skipped_cross_device,
            "skipped_size_mismatch": self.skipped_size_mismatch,
            "skipped_hash_mismatch": self.skipped_hash_mismatch,
            "skipped_locked_or_error": self.skipped_locked_or_error,
            "samples": list(self.samples),
            "warnings": list(self.warnings),
        }


def _sampled_bytes_match(path_a: str, path_b: str, file_size: int) -> bool:
    """头 + 均匀 3 段中段 + 尾（每段 64 KiB）多点抽样对比；≤320 KiB 文件直接全量逐字节对比。"""
    max_full = _SAMPLE_CHUNK_BYTES * _SAMPLE_SEGMENTS
    with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
        if file_size <= max_full:
            return fa.read(file_size) == fb.read(file_size)
        span = file_size - _SAMPLE_CHUNK_BYTES
        offsets = (0, span // 4, span // 2, (span * 3) // 4, span)
        for off in offsets:
            fa.seek(off)
            fb.seek(off)
            if fa.read(_SAMPLE_CHUNK_BYTES) != fb.read(_SAMPLE_CHUNK_BYTES):
                return False
    return True


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _load_json_dict(path: str) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _is_path_within_root(path: str, root: str) -> bool:
    if not path or not root:
        return False
    try:
        norm_p = os.path.normcase(os.path.abspath(path))
        norm_r = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([norm_p, norm_r]) == norm_r
    except ValueError:
        return False


def _join_library_path(library_root: str, rel_path: str) -> str:
    clean_rel = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not clean_rel:
        return ""
    if os.path.isabs(clean_rel):
        return os.path.abspath(clean_rel)
    return os.path.abspath(os.path.join(library_root, clean_rel.replace("/", os.sep)))


def _is_favorites_creator(
    *,
    handle: str,
    group_type: str,
    favcat: Any,
    folder_rel_path: str,
    favorites_subdir_name: str,
) -> bool:
    if str(group_type or "").strip().lower() == "favorites":
        return True
    if favcat is not None and str(favcat).strip() != "":
        try:
            if int(favcat) >= 0:
                return True
        except (TypeError, ValueError):
            pass
    norm_handle = str(handle or "").strip().lower()
    if norm_handle in _FAVORITE_HANDLES or norm_handle.startswith(_FAVORITE_HANDLE_PREFIXES):
        return True
    if favorites_subdir_name:
        clean_folder = str(folder_rel_path or "").replace("\\", "/").strip("/")
        fav_prefix = favorites_subdir_name.replace("\\", "/").strip("/")
        if clean_folder == fav_prefix or clean_folder.startswith(f"{fav_prefix}/"):
            return True
    return False


def _sha256_file(path: str, *, chunk_size: int = _HASH_CHUNK_BYTES) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def _open_readonly_sqlite(db_path: str) -> sqlite3.Connection:
    abs_db = os.path.abspath(db_path)
    # Windows 路径转换为标准 file:/// URI 并以只读模式打开，绝不写库
    uri_path = quote(abs_db.replace("\\", "/"), safe="/:")
    uri = f"file:///{uri_path.lstrip('/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def discover_plugin_targets(
    *,
    project_root: str = _PROJECT_ROOT,
    plugin_root: str | None = None,
    sources: set[str] | None = None,
) -> list[PluginDedupTarget]:
    """发现所有包含 manifest.json 与有效分库的插件目标（零站点硬编码）。"""
    proj = os.path.abspath(project_root)
    base_dir = os.path.abspath(plugin_root) if plugin_root else os.path.join(proj, "plugins")
    if not os.path.isdir(base_dir):
        return []

    plugin_dirs: list[str] = []
    if os.path.isfile(os.path.join(base_dir, "manifest.json")):
        plugin_dirs.append(base_dir)
    else:
        for entry in sorted(os.listdir(base_dir)):
            sub = os.path.join(base_dir, entry)
            if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, "manifest.json")):
                plugin_dirs.append(sub)

    source_filter = {s.strip().lower() for s in sources if s and s.strip()} if sources else None
    targets: list[PluginDedupTarget] = []
    for pdir in plugin_dirs:
        mf = _load_json_dict(os.path.join(pdir, "manifest.json"))
        plugin_id = str(mf.get("id") or os.path.basename(pdir)).strip()
        source = str(mf.get("source") or plugin_id).strip()
        if not plugin_id:
            continue
        if source_filter and plugin_id.lower() not in source_filter and source.lower() not in source_filter:
            continue

        db_rel = str(mf.get("db_path") or f"data/{plugin_id}.db").strip()
        db_path = (
            os.path.abspath(db_rel)
            if os.path.isabs(db_rel)
            else os.path.abspath(os.path.join(pdir, db_rel.replace("/", os.sep)))
        )
        default_cfg = _load_json_dict(os.path.join(pdir, "default_config.json"))
        user_cfg = _load_json_dict(os.path.join(pdir, "config.json"))
        merged_cfg = _deep_merge(default_cfg, user_cfg)
        lib_root = resolve_plugin_library_path(
            pdir,
            merged_cfg,
            manifest=mf,
            project_root=proj,
        )
        targets.append(
            PluginDedupTarget(
                plugin_id=plugin_id,
                source=source,
                db_path=db_path,
                library_root=lib_root,
                favorites_subdir_name=str(mf.get("favorites_subdir_name") or "").strip(),
                supports_sidecar_audio=bool(mf.get("supports_sidecar_audio", False)),
            )
        )
    return targets


def _collect_candidate_groups(
    conn: sqlite3.Connection,
    *,
    library_root: str,
    favorites_subdir_name: str = "",
) -> dict[tuple[str, str, str], list[_FileCandidate]]:
    """步骤 1：只读收集同 `(source, work_id, media_index)` 与 Sidecar 音频的多路径候选组。"""
    groups: dict[tuple[str, str, str], list[_FileCandidate]] = defaultdict(list)
    seen_per_group: dict[tuple[str, str, str], set[str]] = defaultdict(set)

    # 1a. 主媒体文件：按 (source, work_id, media_index) 分组
    media_rows = conn.execute(
        """
        SELECT
            w.id AS work_row_id,
            w.source AS source,
            w.work_id AS work_id,
            m.media_index AS media_index,
            m.rel_path AS rel_path,
            c.handle AS creator_handle,
            c.group_type AS group_type,
            c.favcat AS favcat,
            c.folder_rel_path AS folder_rel_path
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        JOIN media_files m ON m.work_id = w.id
        WHERE w.trashed_at = 0
          AND m.rel_path IS NOT NULL
          AND m.rel_path != ''
        ORDER BY w.id ASC, m.media_index ASC
        """
    ).fetchall()

    for row in media_rows:
        rel_path = str(row["rel_path"] or "").strip()
        abs_path = _join_library_path(library_root, rel_path)
        if not abs_path or not _is_path_within_root(abs_path, library_root):
            continue
        norm_abs = os.path.normcase(abs_path)
        gkey = (str(row["source"]), str(row["work_id"]), f"media:{int(row['media_index'])}")
        if norm_abs in seen_per_group[gkey]:
            continue
        seen_per_group[gkey].add(norm_abs)
        is_fav = _is_favorites_creator(
            handle=str(row["creator_handle"] or ""),
            group_type=str(row["group_type"] or ""),
            favcat=row["favcat"],
            folder_rel_path=str(row["folder_rel_path"] or ""),
            favorites_subdir_name=favorites_subdir_name,
        )
        groups[gkey].append(
            _FileCandidate(
                source=str(row["source"]),
                work_id=str(row["work_id"]),
                work_row_id=int(row["work_row_id"]),
                rel_path=rel_path,
                abs_path=abs_path,
                is_favorites=is_fav,
            )
        )

    # 1b. Sidecar 音频：优先从 works.extra_metadata_json.audio.rel_path 提取，并按同 work 多目录同名文件兜底
    work_rows = conn.execute(
        """
        SELECT
            w.id AS work_row_id,
            w.source AS source,
            w.work_id AS work_id,
            w.extra_metadata_json AS extra_metadata_json,
            c.handle AS creator_handle,
            c.group_type AS group_type,
            c.favcat AS favcat,
            c.folder_rel_path AS folder_rel_path
        FROM works w
        JOIN creators c ON c.id = w.creator_id
        WHERE w.trashed_at = 0
        ORDER BY w.id ASC
        """
    ).fetchall()

    work_folders: dict[tuple[str, str], list[tuple[int, str, bool]]] = defaultdict(list)
    for row in work_rows:
        source = str(row["source"])
        work_id = str(row["work_id"])
        work_row_id = int(row["work_row_id"])
        folder_rel = str(row["folder_rel_path"] or "").strip()
        is_fav = _is_favorites_creator(
            handle=str(row["creator_handle"] or ""),
            group_type=str(row["group_type"] or ""),
            favcat=row["favcat"],
            folder_rel_path=folder_rel,
            favorites_subdir_name=favorites_subdir_name,
        )
        if folder_rel:
            work_folders[(source, work_id)].append((work_row_id, folder_rel, is_fav))

        raw_extra = row["extra_metadata_json"]
        if not raw_extra:
            continue
        try:
            extra = json.loads(raw_extra) if isinstance(raw_extra, str) else {}
        except Exception:
            extra = {}
        audio_info = extra.get("audio") if isinstance(extra, dict) else None
        audio_rel = str(audio_info.get("rel_path") or "").strip() if isinstance(audio_info, dict) else ""
        if not audio_rel:
            continue
        audio_abs = _join_library_path(library_root, audio_rel)
        if not audio_abs or not _is_path_within_root(audio_abs, library_root):
            continue
        fname_key = os.path.basename(audio_abs).lower()
        gkey = (source, work_id, f"sidecar:{fname_key}")
        norm_abs = os.path.normcase(audio_abs)
        if norm_abs not in seen_per_group[gkey]:
            seen_per_group[gkey].add(norm_abs)
            groups[gkey].append(
                _FileCandidate(
                    source=source,
                    work_id=work_id,
                    work_row_id=work_row_id,
                    rel_path=audio_rel,
                    abs_path=audio_abs,
                    is_favorites=is_fav,
                )
            )

    # 兜底扫描：同一 (source, work_id) 落在 >=2 个目录时，检查同目录同名 Sidecar 音频文件
    for (source, work_id), entries in work_folders.items():
        if len(entries) < 2:
            continue
        prefix = f"{work_id}-audio"
        for work_row_id, folder_rel, is_fav in entries:
            folder_abs = _join_library_path(library_root, folder_rel)
            if not folder_abs or not _is_path_within_root(folder_abs, library_root):
                continue
            if not os.path.isdir(folder_abs):
                continue
            for ext in _SIDECAR_AUDIO_EXTS:
                fname = f"{prefix}{ext}"
                cand_abs = os.path.join(folder_abs, fname)
                if not os.path.isfile(cand_abs):
                    continue
                gkey = (source, work_id, f"sidecar:{fname.lower()}")
                norm_abs = os.path.normcase(cand_abs)
                if norm_abs in seen_per_group[gkey]:
                    continue
                seen_per_group[gkey].add(norm_abs)
                rel_p = f"{folder_rel.replace(os.sep, '/').strip('/')}/{fname}"
                groups[gkey].append(
                    _FileCandidate(
                        source=source,
                        work_id=work_id,
                        work_row_id=work_row_id,
                        rel_path=rel_p,
                        abs_path=cand_abs,
                        is_favorites=is_fav,
                    )
                )

    return {k: v for k, v in groups.items() if len(v) >= 2}


def _atomic_replace_with_hardlink(canonical_abs: str, canonical_stat: os.stat_result, duplicate_abs: str) -> None:
    """步骤 5：在目标同目录创建临时硬链接并原子 os.replace（绝不先删再连）。"""
    tmp_link = f"{duplicate_abs}.{os.getpid()}.{uuid.uuid4().hex[:6]}.deduplink.tmp"
    try:
        os.link(canonical_abs, tmp_link)
        tmp_stat = os.lstat(tmp_link)
        if tmp_stat.st_dev != canonical_stat.st_dev or tmp_stat.st_ino != canonical_stat.st_ino:
            raise OSError("temporary hardlink inode verification failed")
        os.replace(tmp_link, duplicate_abs)
    except BaseException:
        try:
            if os.path.lexists(tmp_link):
                os.unlink(tmp_link)
        except OSError:
            pass
        raise


def dedup_single_database(
    *,
    source: str,
    db_path: str,
    library_root: str,
    apply: bool = False,
    strict_hash: bool = False,
    favorites_subdir_name: str = "",
    sample_limit: int = 20,
    show_progress: bool = False,
) -> DedupReport:
    """对单个插件分库及其媒体根目录执行 6 步安全硬链接去重。"""
    report = DedupReport(mode="apply" if apply else "dry-run")
    if not db_path or not os.path.isfile(db_path):
        report.warnings.append(f"[{source}] 跳过：数据库不存在 ({db_path})")
        return report
    if not library_root or not os.path.isdir(library_root):
        report.warnings.append(f"[{source}] 跳过：媒体目录不存在 ({library_root})")
        return report

    report.sources_scanned.append(source)
    conn = _open_readonly_sqlite(db_path)
    try:
        groups = _collect_candidate_groups(
            conn,
            library_root=library_root,
            favorites_subdir_name=favorites_subdir_name,
        )
    finally:
        conn.close()

    total_groups = len(groups)
    start_ts = time.monotonic()
    last_progress_ts = start_ts

    def _emit_progress(done_groups: int, *, force: bool = False) -> None:
        nonlocal last_progress_ts
        if not show_progress or total_groups == 0:
            return
        now = time.monotonic()
        if not force and (now - last_progress_ts) < _PROGRESS_INTERVAL_SEC:
            return
        last_progress_ts = now
        elapsed = now - start_ts
        print(
            f"[进度] {source}: 组 {done_groups}/{total_groups} | "
            f"已查 {report.pairs_checked} 对 | 已硬链 {report.already_hardlinked} | "
            f"{'已合并' if apply else '可合并'} {report.merged_files} ({_format_bytes(report.reclaimed_bytes)}) | "
            f"耗时 {elapsed:.1f}s",
            file=sys.stderr,
            flush=True,
        )

    for group_idx, ((_, _work_id, _slot), candidates) in enumerate(sorted(groups.items()), start=1):
        report.groups_scanned += 1
        # 步骤 2：非收藏夹优先作为主副本；同级按 work_row_id、rel_path 字典序稳定选取
        ordered = sorted(
            candidates,
            key=lambda c: (1 if c.is_favorites else 0, c.work_row_id, os.path.normcase(c.rel_path)),
        )

        # 找到第一个真实存在且非符号链接的有效主副本
        canonical: _FileCandidate | None = None
        canonical_stat: os.stat_result | None = None
        duplicates: list[_FileCandidate] = []
        for idx, cand in enumerate(ordered):
            if canonical is None:
                if os.path.islink(cand.abs_path) or not os.path.isfile(cand.abs_path):
                    report.skipped_missing += 1
                    continue
                try:
                    st = os.lstat(cand.abs_path)
                except OSError as exc:
                    report.skipped_locked_or_error += 1
                    report.warnings.append(f"[{source}] 无法读取主副本状态 {cand.rel_path}: {exc}")
                    continue
                if st.st_size <= 0:
                    report.skipped_size_mismatch += 1
                    report.warnings.append(f"[{source}] 跳过 0 字节文件作为主副本: {cand.rel_path}")
                    continue
                canonical = cand
                canonical_stat = st
                duplicates = ordered[idx + 1 :]
                break

        if canonical is None or canonical_stat is None or not duplicates:
            _emit_progress(group_idx)
            continue

        canonical_sha256: str | None = None
        for dup in duplicates:
            report.pairs_checked += 1
            if os.path.islink(dup.abs_path) or not os.path.isfile(dup.abs_path):
                report.skipped_missing += 1
                continue
            try:
                dup_stat = os.lstat(dup.abs_path)
            except OSError as exc:
                report.skipped_locked_or_error += 1
                report.warnings.append(f"[{source}] 无法读取副本状态 {dup.rel_path}: {exc}")
                continue

            # 步骤 3：NTFS 同盘、Inode 与文件体积预检
            if dup_stat.st_dev != canonical_stat.st_dev:
                report.skipped_cross_device += 1
                continue
            if dup_stat.st_ino == canonical_stat.st_ino:
                report.already_hardlinked += 1
                continue
            if dup_stat.st_size <= 0 or dup_stat.st_size != canonical_stat.st_size:
                report.skipped_size_mismatch += 1
                report.warnings.append(
                    f"[{source}] 体积不一致跳过 ({canonical.rel_path}={canonical_stat.st_size}B vs "
                    f"{dup.rel_path}={dup_stat.st_size}B)"
                )
                continue

            # 步骤 4：默认 5×64 KiB 多点抽样校验（≤320 KiB 等价全量）；--strict-hash 额外执行全量 SHA-256
            try:
                content_match = _sampled_bytes_match(canonical.abs_path, dup.abs_path, dup_stat.st_size)
                if content_match and strict_hash and dup_stat.st_size > (_SAMPLE_CHUNK_BYTES * _SAMPLE_SEGMENTS):
                    if canonical_sha256 is None:
                        canonical_sha256 = _sha256_file(canonical.abs_path)
                    dup_sha256 = _sha256_file(dup.abs_path)
                    content_match = dup_sha256 == canonical_sha256
            except OSError as exc:
                report.skipped_locked_or_error += 1
                report.warnings.append(f"[{source}] 内容读取失败跳过 {dup.rel_path}: {exc}")
                continue

            if not content_match:
                report.skipped_hash_mismatch += 1
                report.warnings.append(
                    f"[{source}] 内容不一致跳过 ({canonical.rel_path} vs {dup.rel_path})"
                )
                continue

            # 步骤 5：演练计数或原子硬链接替换
            if apply:
                try:
                    _atomic_replace_with_hardlink(canonical.abs_path, canonical_stat, dup.abs_path)
                except OSError as exc:
                    if exc.errno == errno.EXDEV:
                        report.skipped_cross_device += 1
                    else:
                        report.skipped_locked_or_error += 1
                        report.warnings.append(f"[{source}] 原子替换失败跳过 {dup.rel_path}: {exc}")
                    continue

            report.merged_files += 1
            report.reclaimed_bytes += dup_stat.st_size
            if len(report.samples) < sample_limit:
                report.samples.append(
                    {
                        "source": source,
                        "work_id": dup.work_id,
                        "canonical": canonical.rel_path,
                        "duplicate": dup.rel_path,
                        "size_bytes": dup_stat.st_size,
                        "status": "merged" if apply else "would_merge",
                    }
                )

        _emit_progress(group_idx)
    _emit_progress(total_groups, force=True)

    return report


def dedup_plugins(
    *,
    project_root: str = _PROJECT_ROOT,
    plugin_root: str | None = None,
    sources: set[str] | None = None,
    apply: bool = False,
    strict_hash: bool = False,
    sample_limit: int = 20,
    show_progress: bool = False,
) -> DedupReport:
    """批量扫描并去重所有匹配插件的历史存量副本。"""
    total = DedupReport(mode="apply" if apply else "dry-run")
    targets = discover_plugin_targets(
        project_root=project_root,
        plugin_root=plugin_root,
        sources=sources,
    )
    for target in targets:
        sub = dedup_single_database(
            source=target.source,
            db_path=target.db_path,
            library_root=target.library_root,
            apply=apply,
            strict_hash=strict_hash,
            favorites_subdir_name=target.favorites_subdir_name,
            sample_limit=sample_limit,
            show_progress=show_progress,
        )
        total.merge_from(sub, sample_limit=sample_limit)
    return total


def format_report_text(report: DedupReport, *, strict_hash: bool = False) -> str:
    """步骤 6：格式化结构化报告文本。"""
    is_apply = report.mode == "apply"
    verify_tag = "全量 SHA-256" if strict_hash else "5×64KiB 多点抽样"
    mode_label = f"正式执行 (--apply, {verify_tag})" if is_apply else f"只读演练 (--dry-run, {verify_tag})"
    action_label = "本次合并文件数" if is_apply else "预计合并文件数"
    reclaim_label = "真实释放空间" if is_apply else "预计释放空间"
    lines = [
        f"=== PhanesDB 历史存量硬链接去重报告 [{mode_label}] ===",
        f"扫描站点: {', '.join(report.sources_scanned) if report.sources_scanned else '(无可用分库)'}",
        f"多副本候选组: {report.groups_scanned}",
        f"检查副本对数: {report.pairs_checked}",
        f"已是硬链接跳过: {report.already_hardlinked}",
        f"{action_label}: {report.merged_files}",
        f"{reclaim_label}: {_format_bytes(report.reclaimed_bytes)} ({report.reclaimed_bytes} B)",
        (
            "其他跳过统计: "
            f"缺失={report.skipped_missing}, "
            f"跨盘={report.skipped_cross_device}, "
            f"体积不符={report.skipped_size_mismatch}, "
            f"内容不符={report.skipped_hash_mismatch}, "
            f"锁定/异常={report.skipped_locked_or_error}"
        ),
    ]
    if report.samples:
        lines.append(f"\n明细抽样 (前 {len(report.samples)} 条):")
        for item in report.samples:
            lines.append(
                f"  - [{item['source']}] work={item['work_id']} ({_format_bytes(item['size_bytes'])}): "
                f"{item['duplicate']} -> {item['canonical']}"
            )
    if report.warnings:
        lines.append(f"\n警告与跳过说明 ({len(report.warnings)} 条):")
        for w in report.warnings[:20]:
            lines.append(f"  ! {w}")
        if len(report.warnings) > 20:
            lines.append(f"  ... 其余 {len(report.warnings) - 20} 条警告已省略")
    if is_apply and report.merged_files > 0:
        lines.append("\n提示: 如 PhanesDB 正在运行，建议重启应用或在页面触发一次总览刷新以同步首屏快照。")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="PhanesDB 历史存量媒体库 NTFS 硬链接安全去重工具（默认 --dry-run 只读演练）。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只读演练模式（默认），仅统计与抽样，不修改磁盘文件。")
    mode.add_argument("--apply", action="store_true", help="执行真实硬链接原子替换。")
    parser.add_argument(
        "--strict-hash",
        action="store_true",
        help="对大于 320 KiB 的文件追加完整流式 SHA-256 全量逐字节校验（默认使用头+3中段+尾 5×64 KiB 抽样校验）。",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        help="仅处理指定插件/数据源 ID（可多次传入或用逗号分隔，如 --source twitter）。",
    )
    parser.add_argument(
        "--plugin-root",
        default=None,
        help="自定义 plugins 目录（或单个插件目录）路径，默认使用项目根目录下 plugins/。",
    )
    parser.add_argument(
        "--project-root",
        default=_PROJECT_ROOT,
        help="PhanesDB 项目根目录路径（默认自动推断）。",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="关闭扫描过程中的实时进度输出。",
    )
    parser.add_argument(
        "--sample-limit",
        type=int,
        default=20,
        help="报告明细抽样上限（默认 20）。",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结构化报告。")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    sources: set[str] = set()
    for raw in args.source or []:
        for part in str(raw).split(","):
            if part.strip():
                sources.add(part.strip())

    report = dedup_plugins(
        project_root=args.project_root,
        plugin_root=args.plugin_root,
        sources=sources or None,
        apply=bool(args.apply),
        strict_hash=bool(args.strict_hash),
        sample_limit=max(0, int(args.sample_limit)),
        show_progress=not bool(args.quiet or args.json),
    )
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_report_text(report, strict_hash=bool(args.strict_hash)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
