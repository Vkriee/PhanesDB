"""
PhanesDB 版本更新数据迁移调度器 (tools/migrations/runner.py)。

职责：
1. 扫描 tools/migrations/ 下按序号命名的迁移脚本 (如 001_thumbs_to_db.py)
2. 对比 data/migration_state.json，仅按顺序增量执行未运行过的迁移脚本
3. 全新空项目首次部署时，自动标记当前最新编号并跳过历史迁移
"""

from __future__ import annotations

import contextvars
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from typing import Any, Callable

MIGRATION_FILE_RE = re.compile(r"^(\d{3})_([a-zA-Z0-9_]+)\.py$")
DEFAULT_BACKUP_RETENTION_DAYS = 7
_WIN_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_CURRENT_UPDATE_CTX: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar(
    "phanes_migration_update_ctx",
    default=("", ""),
)


def migration_backups_dir(project_root: str) -> str:
    return os.path.join(os.path.abspath(project_root), "data", "migration_backups")


def _migrations_dir(project_root: str) -> str:
    return os.path.join(os.path.abspath(project_root), "tools", "migrations")


def _state_path(project_root: str) -> str:
    return os.path.join(os.path.abspath(project_root), "data", "migration_state.json")


def discover_migrations(project_root: str) -> list[tuple[int, str, str]]:
    """返回按编号升序排列的 (id, name, abs_path) 列表。"""
    mdir = _migrations_dir(project_root)
    if not os.path.isdir(mdir):
        return []
    found: list[tuple[int, str, str]] = []
    for fn in os.listdir(mdir):
        m = MIGRATION_FILE_RE.match(fn)
        if not m:
            continue
        mig_id = int(m.group(1))
        mig_name = f"{m.group(1)}_{m.group(2)}"
        found.append((mig_id, mig_name, os.path.join(mdir, fn)))
    found.sort(key=lambda x: x[0])
    return found


def load_migration_state(project_root: str) -> dict[str, Any]:
    path = _state_path(project_root)
    if not os.path.isfile(path):
        return {"last_applied": 0, "history": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {
                "last_applied": int(data.get("last_applied") or 0),
                "history": list(data.get("history") or []),
            }
    except Exception:
        pass
    return {"last_applied": 0, "history": []}


def save_migration_state(project_root: str, state: dict[str, Any]) -> None:
    path = _state_path(project_root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _has_legacy_data(project_root: str) -> bool:
    """判断当前目录是否存在需要迁移的旧版运行数据。"""
    root = os.path.abspath(project_root)
    for sub in ("data/thumbs", "data/avatars"):
        p = os.path.join(root, sub)
        if os.path.isdir(p):
            for _, _, files in os.walk(p):
                if files:
                    return True
    plugins_dir = os.path.join(root, "plugins")
    if os.path.isdir(plugins_dir):
        for name in os.listdir(plugins_dir):
            db_dir = os.path.join(plugins_dir, name, "data")
            if os.path.isdir(db_dir):
                for fn in os.listdir(db_dir):
                    if fn.endswith(".db"):
                        return True
    return False


def ensure_fresh_install_state(project_root: str) -> dict[str, Any]:
    """
    若为全新空项目初次部署（无 migration_state.json 且无旧版运行数据），
    自动将 migration_state.json 标记为当前最新迁移编号，跳过历史迁移。
    """
    path = _state_path(project_root)
    if os.path.isfile(path):
        return load_migration_state(project_root)
    if _has_legacy_data(project_root):
        return {"last_applied": 0, "history": []}
    migs = discover_migrations(project_root)
    latest_id = migs[-1][0] if migs else 0
    state = {
        "last_applied": latest_id,
        "history": [
            {
                "id": latest_id,
                "name": "fresh_install_baseline",
                "applied_at": int(time.time()),
                "skipped": True,
            }
        ]
        if latest_id > 0
        else [],
    }
    save_migration_state(project_root, state)
    return state


def _load_module(name: str, file_path: str):
    spec = importlib.util.spec_from_file_location(f"phanes_mig_{name}", file_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载迁移脚本: {file_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_pending_migrations(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
    *,
    update_version: str = "",
    update_id: str = "",
) -> dict[str, Any]:
    """按顺序执行所有未应用的数据迁移脚本，并在每步完成后原子持久化状态。"""
    root = os.path.abspath(project_root)
    state = load_migration_state(root)
    last_applied = int(state.get("last_applied") or 0)
    migs = discover_migrations(root)
    pending = [m for m in migs if m[0] > last_applied]

    if not pending:
        if progress_cb:
            progress_cb("当前数据已是最新格式，无需执行迁移。")
        return {"applied": [], "last_applied": last_applied}

    clean_ver = str(update_version or "").strip()
    clean_uid = str(update_id or "").strip()
    ctx_token = None
    if clean_ver or clean_uid:
        ctx_token = _CURRENT_UPDATE_CTX.set((clean_ver, clean_uid))

    applied_records: list[dict[str, Any]] = []
    try:
        for mig_id, mig_name, mig_path in pending:
            if progress_cb:
                progress_cb(f"正在执行数据迁移 [{mig_name}] ...")
            mod = _load_module(mig_name, mig_path)
            if not hasattr(mod, "migrate"):
                raise RuntimeError(f"迁移脚本 {mig_name} 缺少 migrate(project_root, progress_cb=...) 入口函数")
            result = mod.migrate(root, progress_cb=progress_cb)
            rec = {
                "id": mig_id,
                "name": mig_name,
                "applied_at": int(time.time()),
                "result": result if isinstance(result, dict) else {},
            }
            state["last_applied"] = mig_id
            state.setdefault("history", []).append(rec)
            save_migration_state(root, state)
            applied_records.append(rec)
            if progress_cb:
                progress_cb(f"数据迁移 [{mig_name}] 完成。")
    finally:
        if ctx_token is not None:
            _CURRENT_UPDATE_CTX.reset(ctx_token)

    return {"applied": applied_records, "last_applied": state["last_applied"]}


def create_migration_backup(
    project_root: str,
    mig_name: str,
    targets: list[str],
    *,
    retention_days: int = DEFAULT_BACKUP_RETENTION_DAYS,
    now_ts: int | None = None,
    update_version: str | None = None,
    update_id: str | None = None,
) -> str | None:
    """
    在迁移脚本修改不可再生的核心数据前，将指定文件或目录备份至
    `data/migration_backups/<YYYYMMDD_HHMMSS>_<mig_name>/`，并写入 manifest.json。
    若目标均不存在则返回 None。
    """
    root = os.path.abspath(project_root)
    existing: list[str] = []
    for raw in targets:
        if not raw:
            continue
        abs_p = os.path.abspath(raw) if os.path.isabs(raw) else os.path.abspath(os.path.join(root, raw))
        if os.path.exists(abs_p):
            existing.append(abs_p)
    if not existing:
        return None

    ts = int(now_ts if now_ts is not None else time.time())
    safe_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(mig_name or "migration")).strip("_") or "migration"
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(ts))
    backups_root = migration_backups_dir(root)
    backup_dir = os.path.join(backups_root, f"{stamp}_{safe_name}")
    suffix = 1
    while os.path.exists(backup_dir):
        backup_dir = os.path.join(backups_root, f"{stamp}_{safe_name}_{suffix}")
        suffix += 1

    files_dir = os.path.join(backup_dir, "files")
    os.makedirs(files_dir, exist_ok=True)

    backed_up: list[str] = []
    for abs_p in existing:
        try:
            rel = os.path.relpath(abs_p, root)
            if rel.startswith(".."):
                rel = os.path.basename(abs_p)
        except ValueError:
            rel = os.path.basename(abs_p)
        dst = os.path.join(files_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(abs_p):
            shutil.copytree(abs_p, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(abs_p, dst)
        backed_up.append(rel.replace("\\", "/"))

    ctx_ver, ctx_uid = _CURRENT_UPDATE_CTX.get()
    eff_version = str(update_version if update_version is not None else ctx_ver).strip()
    eff_update_id = str(update_id if update_id is not None else ctx_uid).strip()

    manifest: dict[str, Any] = {
        "migration": mig_name,
        "created_at": ts,
        "retention_days": max(1, int(retention_days or DEFAULT_BACKUP_RETENTION_DAYS)),
        "first_healthy_run_at": None,
        "targets": backed_up,
    }
    if eff_version:
        manifest["update_version"] = eff_version
    if eff_update_id:
        manifest["update_id"] = eff_update_id
    manifest_path = os.path.join(backup_dir, "manifest.json")
    tmp = f"{manifest_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, manifest_path)
    return backup_dir


def cleanup_expired_migration_backups(
    project_root: str,
    *,
    retention_days: int = DEFAULT_BACKUP_RETENTION_DAYS,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """
    仅在软件正常启动并完成健康预热后调用：
    - 首次正常运行发现某份迁移备份时，记录其 `first_healthy_run_at`（不会在首次启动立即删除）；
    - 自 `first_healthy_run_at` 起满 `retention_days` 天（默认 7 天）后，自动删除过期备份目录。
    """
    root = os.path.abspath(project_root)
    backups_root = migration_backups_dir(root)
    if not os.path.isdir(backups_root):
        return {"checked": 0, "stamped": [], "removed": [], "kept": []}

    now = int(now_ts if now_ts is not None else time.time())
    default_days = max(1, int(retention_days or DEFAULT_BACKUP_RETENTION_DAYS))
    checked = 0
    stamped: list[str] = []
    removed: list[str] = []
    kept: list[str] = []

    for entry in sorted(os.listdir(backups_root)):
        bdir = os.path.join(backups_root, entry)
        if not os.path.isdir(bdir):
            continue
        checked += 1
        manifest_path = os.path.join(bdir, "manifest.json")
        manifest: dict[str, Any] = {}
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    manifest = loaded
            except Exception:
                manifest = {}

        if not manifest:
            try:
                ctime = int(os.path.getmtime(bdir))
            except OSError:
                ctime = now
            manifest = {
                "migration": entry,
                "created_at": ctime,
                "retention_days": default_days,
                "first_healthy_run_at": None,
                "targets": [],
            }

        eff_days = max(1, int(manifest.get("retention_days") or default_days))
        first_healthy = manifest.get("first_healthy_run_at")
        if first_healthy is None:
            manifest["first_healthy_run_at"] = now
            try:
                tmp = f"{manifest_path}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, manifest_path)
            except OSError:
                pass
            stamped.append(entry)
            kept.append(entry)
            continue

        elapsed = now - int(first_healthy)
        if elapsed >= eff_days * 86400:
            try:
                shutil.rmtree(bdir)
                removed.append(entry)
            except OSError:
                kept.append(entry)
        else:
            kept.append(entry)

    if removed:
        try:
            if os.path.isdir(backups_root) and not os.listdir(backups_root):
                os.rmdir(backups_root)
        except OSError:
            pass
        try:
            state = load_migration_state(root)
            state["last_backup_cleanup_at"] = now
            save_migration_state(root, state)
        except OSError:
            pass

    return {"checked": checked, "stamped": stamped, "removed": removed, "kept": kept}


def _is_safe_dir_name(name: str) -> bool:
    if not name or not isinstance(name, str):
        return False
    if name in (".", "..") or "\x00" in name:
        return False
    if "/" in name or "\\" in name or ":" in name or ".." in name:
        return False
    return os.path.basename(name) == name


def _is_link_or_junction(path: str) -> bool:
    try:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction) and isjunction(path):
            return True
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & _WIN_REPARSE_POINT_ATTR:
            return True
    except OSError:
        return True
    return False


def _is_strictly_inside(target: str, base_resolved: Path) -> bool:
    try:
        target_resolved = Path(target).resolve()
    except OSError:
        return False
    return target_resolved != base_resolved and target_resolved.is_relative_to(base_resolved)


def _read_manifest_safe(bdir: str, entry: str) -> dict[str, Any]:
    manifest_path = os.path.join(bdir, "manifest.json")
    manifest: dict[str, Any] = {}
    if os.path.isfile(manifest_path) and not _is_link_or_junction(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                manifest = loaded
        except Exception:
            manifest = {}
    if not manifest:
        try:
            ctime = int(os.path.getmtime(bdir))
        except OSError:
            ctime = int(time.time())
        manifest = {
            "migration": entry,
            "created_at": ctime,
            "retention_days": DEFAULT_BACKUP_RETENTION_DAYS,
            "first_healthy_run_at": None,
            "targets": [],
        }
    return manifest


def _measure_backup_dir(bdir: str) -> tuple[int, int]:
    """安全统计备份目录的 (有效文件数, 总字节数)，跳过符号链接与重解析点。"""
    files_subdir = os.path.join(bdir, "files")
    has_files_dir = os.path.isdir(files_subdir) and not _is_link_or_junction(files_subdir)
    payload_count = 0
    total_files = 0
    total_bytes = 0
    for cur_root, dirs, files in os.walk(bdir, followlinks=False):
        dirs[:] = [d for d in dirs if not _is_link_or_junction(os.path.join(cur_root, d))]
        for fn in files:
            fp = os.path.join(cur_root, fn)
            if _is_link_or_junction(fp):
                continue
            try:
                sz = os.lstat(fp).st_size
            except OSError:
                continue
            total_files += 1
            total_bytes += max(0, int(sz))
            if has_files_dir:
                try:
                    if Path(fp).is_relative_to(Path(files_subdir)):
                        payload_count += 1
                except ValueError:
                    pass
    return (payload_count if has_files_dir else total_files), total_bytes


def _calc_remaining_days(manifest: dict[str, Any], now: int) -> int:
    eff_days = max(1, int(manifest.get("retention_days") or DEFAULT_BACKUP_RETENTION_DAYS))
    first_healthy = manifest.get("first_healthy_run_at")
    if first_healthy is None:
        return eff_days
    try:
        elapsed = max(0, now - int(first_healthy))
    except (TypeError, ValueError):
        return eff_days
    remaining_sec = eff_days * 86400 - elapsed
    if remaining_sec <= 0:
        return 0
    return (remaining_sec + 86399) // 86400


def list_migration_backups(
    project_root: str,
    *,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    """
    扫描 data/migration_backups/ 并按更新批次 (update_id) 归并备份列表。
    无 update_id 的历史备份保持单目录成一条；返回按 created_at 降序排列。
    """
    root = os.path.abspath(project_root)
    backups_root = migration_backups_dir(root)
    if not os.path.isdir(backups_root) or _is_link_or_junction(backups_root):
        return []

    base_resolved = Path(backups_root).resolve()
    now = int(now_ts if now_ts is not None else time.time())
    groups: dict[str, dict[str, Any]] = {}

    try:
        entries = sorted(os.listdir(backups_root))
    except OSError:
        return []

    for entry in entries:
        if not _is_safe_dir_name(entry):
            continue
        bdir = os.path.join(backups_root, entry)
        if _is_link_or_junction(bdir) or not os.path.isdir(bdir):
            continue
        if not _is_strictly_inside(bdir, base_resolved):
            continue

        manifest = _read_manifest_safe(bdir, entry)
        mig_name = str(manifest.get("migration") or entry).strip() or entry
        update_ver = str(manifest.get("update_version") or "").strip()
        raw_uid = str(manifest.get("update_id") or "").strip()
        use_uid = raw_uid if _is_safe_dir_name(raw_uid) else ""
        try:
            created_at = int(manifest.get("created_at") or os.path.getmtime(bdir))
        except (TypeError, ValueError, OSError):
            created_at = now
        file_count, size_bytes = _measure_backup_dir(bdir)
        rem_days = _calc_remaining_days(manifest, now)

        group_key = f"batch_{use_uid}" if use_uid else f"dir_{entry}"
        backup_id = use_uid if use_uid else entry
        grp = groups.get(group_key)
        if grp is None:
            groups[group_key] = {
                "backup_id": backup_id,
                "version": update_ver,
                "migrations": [mig_name],
                "dir_names": [entry],
                "file_count": file_count,
                "size_bytes": size_bytes,
                "created_at": created_at,
                "remaining_days": rem_days,
            }
        else:
            if not grp["version"] and update_ver:
                grp["version"] = update_ver
            if mig_name not in grp["migrations"]:
                grp["migrations"].append(mig_name)
            grp["dir_names"].append(entry)
            grp["file_count"] += file_count
            grp["size_bytes"] += size_bytes
            if created_at > grp["created_at"]:
                grp["created_at"] = created_at
            if rem_days < grp["remaining_days"]:
                grp["remaining_days"] = rem_days

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for grp in groups.values():
        bid = grp["backup_id"]
        if bid in seen_ids:
            bid = grp["dir_names"][0]
        seen_ids.add(bid)
        ver = grp["version"]
        migs: list[str] = grp["migrations"]
        if ver:
            label = f"{ver} 版本的备份"
        elif len(migs) == 1:
            label = f"历史备份（{migs[0]}）"
        else:
            label = f"历史备份（{migs[0]} 等 {len(migs)} 项）"
        items.append(
            {
                "backup_id": bid,
                "version": ver,
                "label": label,
                "migrations": migs,
                "dir_names": sorted(grp["dir_names"]),
                "file_count": int(grp["file_count"]),
                "size_bytes": int(grp["size_bytes"]),
                "created_at": int(grp["created_at"]),
                "remaining_days": int(grp["remaining_days"]),
            }
        )

    items.sort(key=lambda x: (x["created_at"], x["backup_id"]), reverse=True)
    return items


def _remove_safe_backup_dir(backups_root: str, base_resolved: Path, entry: str) -> tuple[bool, int]:
    if not _is_safe_dir_name(entry):
        return False, 0
    target = os.path.join(backups_root, entry)
    if _is_link_or_junction(target) or not os.path.isdir(target):
        return False, 0
    if not _is_strictly_inside(target, base_resolved):
        return False, 0
    _, size_bytes = _measure_backup_dir(target)
    try:
        shutil.rmtree(target)
    except OSError:
        return False, 0
    return True, size_bytes


def delete_migration_backup(project_root: str, backup_id: str) -> dict[str, Any]:
    """按 backup_id 删除对应批次的全部安全备份目录，严格防止目录穿越。"""
    bid = str(backup_id or "").strip()
    if not _is_safe_dir_name(bid):
        raise ValueError("非法的备份标识")

    root = os.path.abspath(project_root)
    backups_root = migration_backups_dir(root)
    if not os.path.isdir(backups_root) or _is_link_or_junction(backups_root):
        return {"ok": False, "not_found": True, "error": "未找到对应的备份", "deleted_dirs": 0, "freed_bytes": 0}

    matched = next((item for item in list_migration_backups(root) if item["backup_id"] == bid), None)
    if matched is None:
        return {"ok": False, "not_found": True, "error": "未找到对应的备份", "deleted_dirs": 0, "freed_bytes": 0}

    base_resolved = Path(backups_root).resolve()
    deleted_dirs = 0
    freed_bytes = 0
    for dn in matched["dir_names"]:
        removed, sz = _remove_safe_backup_dir(backups_root, base_resolved, dn)
        if removed:
            deleted_dirs += 1
            freed_bytes += sz

    if deleted_dirs > 0:
        try:
            if os.path.isdir(backups_root) and not os.listdir(backups_root):
                os.rmdir(backups_root)
        except OSError:
            pass
    return {"ok": True, "deleted_dirs": deleted_dirs, "freed_bytes": freed_bytes}


def clear_all_migration_backups(project_root: str) -> dict[str, Any]:
    """安全清空 data/migration_backups/ 下全部有效备份目录，返回删除数量与释放字节数。"""
    root = os.path.abspath(project_root)
    backups_root = migration_backups_dir(root)
    if not os.path.isdir(backups_root) or _is_link_or_junction(backups_root):
        return {"ok": True, "deleted_dirs": 0, "freed_bytes": 0}

    base_resolved = Path(backups_root).resolve()
    deleted_dirs = 0
    freed_bytes = 0
    try:
        entries = sorted(os.listdir(backups_root))
    except OSError:
        return {"ok": True, "deleted_dirs": 0, "freed_bytes": 0}

    for entry in entries:
        removed, sz = _remove_safe_backup_dir(backups_root, base_resolved, entry)
        if removed:
            deleted_dirs += 1
            freed_bytes += sz

    if deleted_dirs > 0:
        try:
            if os.path.isdir(backups_root) and not os.listdir(backups_root):
                os.rmdir(backups_root)
        except OSError:
            pass
    return {"ok": True, "deleted_dirs": deleted_dirs, "freed_bytes": freed_bytes}


if __name__ == "__main__":
    default_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if default_root not in sys.path:
        sys.path.insert(0, default_root)
    root_arg = sys.argv[1] if len(sys.argv) > 1 else default_root
    run_pending_migrations(root_arg, progress_cb=lambda msg: print(f"[Migration] {msg}", flush=True))
