"""PhanesDB 正式发布版轻量更新包下载、校验与原子替换模块 (tools/apply_release_update.py)。

仅使用 Python 标准库（复用 core.release_meta / core.release_updater）：
1. 从公开分发仓拉取最新正式发布元信息，校验版本与 Python 次版本兼容性
2. 按代理设置安全下载 patch 更新包与 SHA256SUMS.txt（强制 HTTPS + GitHub 白名单）
3. 校验 SHA-256 与 ZIP 安全性（拦截 zip-slip、符号链接及任何用户数据/插件/.venv 路径）
4. 先解压至暂存目录，整目录原子切换 ui/dist、带失败回滚替换程序文件并清理旧版已删文件
5. 绝不调用 Node.js/npm 或 C# 编译器，按需同步 Python 依赖、执行数据迁移后重启
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time
from typing import Any, Callable
import urllib.request
import zipfile

try:
  from core.release_meta import (
    RELEASE_INFO_FILE,
    RELEASE_MANIFEST_FILE,
    is_allowed_github_url,
    is_newer_version,
    is_protected_rel_path,
    is_safe_rel_path,
    load_release_info,
    load_release_manifest,
    normalize_rel_path,
    parse_python_minor,
    parse_sha256sums,
  )
  from core.release_updater import build_github_opener, fetch_latest_release_bundle
except ImportError:
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
  from core.release_meta import (  # type: ignore[no-redef]
    RELEASE_INFO_FILE,
    RELEASE_MANIFEST_FILE,
    is_allowed_github_url,
    is_newer_version,
    is_protected_rel_path,
    is_safe_rel_path,
    load_release_info,
    load_release_manifest,
    normalize_rel_path,
    parse_python_minor,
    parse_sha256sums,
  )
  from core.release_updater import build_github_opener, fetch_latest_release_bundle  # type: ignore[no-redef]

_USER_AGENT = "PhanesDB-ReleaseUpdater/1.0"
_MAX_CHECKSUMS_BYTES = 1024 * 1024
_MAX_PATCH_BYTES = 256 * 1024 * 1024
_CHUNK_BYTES = 256 * 1024
_HOST_DEP_RELS: tuple[str, ...] = (
  "host/PhanesDBHost.cs",
  "host/ThemeDefaults.cs",
  "host/phanesdb.ico",
  "host/phanesdb.svg",
  "host/build_icon.py",
  "ui/src/theme/presets/dark.json",
  "ui/src/theme/tokenRegistry.ts",
  "tools/gen_host_theme_defaults.py",
)
_ICON_DEP_RELS: tuple[str, ...] = ("host/phanesdb.svg", "host/build_icon.py")
_METADATA_FILES: frozenset[str] = frozenset({RELEASE_INFO_FILE, RELEASE_MANIFEST_FILE})


def _ceil_dos_even_second(ts: float) -> float:
  sec = int(ts) + 2
  return float(sec + 1 if sec % 2 else sec)


def _download_github_file(
  opener: urllib.request.OpenerDirector,
  url: str,
  dest_path: Path,
  *,
  max_bytes: int,
  timeout: float = 120.0,
  log_cb: Callable[[str], None] | None = None,
  is_cancelled: Callable[[], bool] | None = None,
  label: str = "更新文件",
) -> str:
  """流式下载受信任的 GitHub 资产文件并返回其 SHA-256（小写）。"""
  if not is_allowed_github_url(url):
    raise RuntimeError(f"已拒绝非受信任的下载地址: {url}")
  dest_path.parent.mkdir(parents=True, exist_ok=True)
  part_path = dest_path.with_name(dest_path.name + ".part")
  req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}, method="GET")
  hasher = hashlib.sha256()
  total_read = 0
  last_pct = -1
  try:
    with opener.open(req, timeout=timeout) as resp, part_path.open("wb") as out:
      content_len_raw = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
      expected_size = int(content_len_raw) if (content_len_raw and str(content_len_raw).isdigit()) else 0
      if expected_size > max_bytes:
        raise RuntimeError(f"{label}体积超出安全上限（{expected_size} 字节）。")
      while True:
        if is_cancelled is not None and is_cancelled():
          raise InterruptedError("用户取消更新")
        chunk = resp.read(_CHUNK_BYTES)
        if not chunk:
          break
        total_read += len(chunk)
        if total_read > max_bytes:
          raise RuntimeError(f"{label}体积超出安全上限。")
        hasher.update(chunk)
        out.write(chunk)
        if log_cb and expected_size > 0:
          pct = min(100, int(total_read * 100 / expected_size))
          if pct // 10 > last_pct // 10:
            last_pct = pct
            log_cb(f"正在下载{label}… {pct}%（{total_read / 1024 / 1024:.2f} / {expected_size / 1024 / 1024:.2f} MiB）")
    os.replace(part_path, dest_path)
    return hasher.hexdigest().lower()
  except Exception:
    try:
      if part_path.exists():
        part_path.unlink()
    except OSError:
      pass
    raise


def verify_and_extract_patch_zip(
  zip_path: Path,
  staging_dir: Path,
  *,
  expected_sha256: str,
  expected_repo: str,
  local_python_minor: str,
) -> dict[str, Any]:
  """校验更新包 SHA-256、路径安全、Python 兼容性并安全解压至暂存目录。"""
  actual_hash = hashlib.sha256()
  with zip_path.open("rb") as f:
    while True:
      chunk = f.read(1024 * 1024)
      if not chunk:
        break
      actual_hash.update(chunk)
  digest = actual_hash.hexdigest().lower()
  if not expected_sha256 or digest != expected_sha256.lower():
    raise RuntimeError("更新包完整性校验失败（SHA-256 不匹配），已中止更新且未改动本地文件。")

  staging_dir.mkdir(parents=True, exist_ok=True)
  seen_rels: set[str] = set()
  with zipfile.ZipFile(zip_path, "r") as zf:
    infos = [zi for zi in zf.infolist() if not zi.is_dir()]
    if not infos:
      raise RuntimeError("更新包为空，已中止更新。")

    # 识别统一的顶层目录前缀（如 PhanesDB/）
    prefixes = {zi.filename.replace("\\", "/").split("/", 1)[0] for zi in infos if "/" in zi.filename.replace("\\", "/")}
    strip_prefix = f"{next(iter(prefixes))}/" if (len(prefixes) == 1 and all(zi.filename.replace("\\", "/").startswith(f"{next(iter(prefixes))}/") for zi in infos)) else ""

    for zi in infos:
      mode = (zi.external_attr >> 16) & 0o170000
      if mode == stat.S_IFLNK:
        raise RuntimeError(f"更新包包含不安全的符号链接条目: {zi.filename}")
      raw_name = zi.filename.replace("\\", "/")
      rel = raw_name[len(strip_prefix):] if (strip_prefix and raw_name.startswith(strip_prefix)) else raw_name
      rel = normalize_rel_path(rel)
      if not is_safe_rel_path(rel):
        raise RuntimeError(f"更新包包含不安全路径: {zi.filename}")
      if is_protected_rel_path(rel):
        raise RuntimeError(f"更新包包含受保护路径，已拒绝覆盖: {rel}")
      if rel in seen_rels:
        raise RuntimeError(f"更新包存在重复路径条目: {rel}")
      seen_rels.add(rel)

      dst = staging_dir / rel
      dst.parent.mkdir(parents=True, exist_ok=True)
      with zf.open(zi, "r") as src, dst.open("wb") as out:
        shutil.copyfileobj(src, out, length=1024 * 1024)

  info_path = staging_dir / RELEASE_INFO_FILE
  manifest_path = staging_dir / RELEASE_MANIFEST_FILE
  if not info_path.is_file() or not manifest_path.is_file():
    raise RuntimeError("更新包缺少正式版元信息或文件清单。")
  new_info = json.loads(info_path.read_text(encoding="utf-8"))
  if str(new_info.get("channel") or "").lower() != "release":
    raise RuntimeError("更新包渠道标记异常。")
  if str(new_info.get("repo") or "").strip().lower() != expected_repo.strip().lower():
    raise RuntimeError("更新包来源仓库与当前安装不一致，已拒绝应用。")

  remote_py = parse_python_minor(str(new_info.get("python_version") or ""))
  local_py = parse_python_minor(local_python_minor)
  if remote_py and local_py and remote_py != local_py:
    raise RuntimeError(
      f"新版需要 Python {remote_py} 运行环境（当前为 {local_py}），请前往发布页面下载完整安装包升级。"
    )

  manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
  new_files_raw = manifest_obj.get("files")
  if not isinstance(new_files_raw, list) or not new_files_raw:
    raise RuntimeError("更新包文件清单格式异常。")
  new_files: list[str] = []
  for item in new_files_raw:
    if not isinstance(item, str):
      raise RuntimeError(f"更新包清单存在非法项: {item!r}")
    rel = normalize_rel_path(item)
    if not is_safe_rel_path(rel) or is_protected_rel_path(rel):
      raise RuntimeError(f"更新包清单包含非法或受保护路径: {rel}")
    if not (staging_dir / rel).is_file():
      raise RuntimeError(f"更新包清单中的文件缺失: {rel}")
    new_files.append(rel)

  if not (staging_dir / "ui" / "dist" / "index.html").is_file():
    raise RuntimeError("更新包缺少预构建前端界面 (ui/dist/index.html)。")
  return {"release_info": new_info, "manifest_files": new_files}


def _align_host_timestamps(root_dir: Path) -> None:
  ico_path = root_dir / "host" / "phanesdb.ico"
  exe_path = root_dir / "host" / "PhanesDBHost.exe"
  if ico_path.is_file():
    dep_mtimes = [(root_dir / rel).stat().st_mtime for rel in _ICON_DEP_RELS if (root_dir / rel).is_file()]
    if dep_mtimes:
      ts = _ceil_dos_even_second(max(dep_mtimes))
      os.utime(ico_path, (ts, ts))
  if exe_path.is_file():
    dep_mtimes = [(root_dir / rel).stat().st_mtime for rel in _HOST_DEP_RELS if (root_dir / rel).is_file()]
    if dep_mtimes:
      ts = _ceil_dos_even_second(max(dep_mtimes))
      os.utime(exe_path, (ts, ts))


def _is_strictly_inside(path: Path, base: Path) -> bool:
  try:
    path.resolve().relative_to(base.resolve())
    return True
  except ValueError:
    return False


def apply_staged_release(
  root_dir: Path,
  staging_dir: Path,
  *,
  old_manifest: list[str] | None,
  new_manifest: list[str],
  backup_dir: Path,
  before_commit_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
  """将暂存目录原子应用至安装目录；任何异常均自动完整回滚。"""
  backup_dir.mkdir(parents=True, exist_ok=True)
  old_files_bak = backup_dir / "files"
  old_deleted_bak = backup_dir / "deleted"
  ui_dist_bak = backup_dir / "ui_dist"
  ui_dist_target = root_dir / "ui" / "dist"
  ui_dist_staged = staging_dir / "ui" / "dist"

  # 记录回滚动作（逆序执行）
  rollback_actions: list[Callable[[], None]] = []
  replaced_count = 0
  deleted_count = 0
  req_before = (root_dir / "requirements.txt").read_bytes().replace(b"\r\n", b"\n") if (root_dir / "requirements.txt").is_file() else b""

  try:
    # 1. 整目录原子切换 ui/dist（消除旧版残留分片资源）
    if ui_dist_staged.is_dir():
      ui_dist_target.parent.mkdir(parents=True, exist_ok=True)
      had_old_dist = ui_dist_target.exists()
      if had_old_dist:
        shutil.move(str(ui_dist_target), str(ui_dist_bak))
      shutil.move(str(ui_dist_staged), str(ui_dist_target))

      def _rollback_dist(had_old: bool = had_old_dist) -> None:
        if ui_dist_target.exists():
          shutil.rmtree(ui_dist_target, ignore_errors=True)
        if had_old and ui_dist_bak.exists():
          shutil.move(str(ui_dist_bak), str(ui_dist_target))

      rollback_actions.append(_rollback_dist)

    # 2. 逐文件原子替换非 ui/dist 程序文件（元数据文件留到最后提交）
    stage_files: list[str] = []
    for rel in new_manifest:
      if rel.startswith("ui/dist/") or rel in _METADATA_FILES:
        continue
      stage_files.append(rel)

    for rel in stage_files:
      if not is_safe_rel_path(rel) or is_protected_rel_path(rel):
        raise RuntimeError(f"拒绝写入受保护路径: {rel}")
      src = staging_dir / rel
      dst = root_dir / rel
      if not _is_strictly_inside(dst, root_dir):
        raise RuntimeError(f"目标路径越界: {rel}")
      if before_commit_hook is not None:
        before_commit_hook(rel)

      dst.parent.mkdir(parents=True, exist_ok=True)
      existed = dst.is_file()
      bak_copy = old_files_bak / rel
      if existed:
        bak_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dst, bak_copy)
      tmp_dst = dst.with_name(dst.name + ".upd_tmp")
      shutil.copy2(src, tmp_dst)
      try:
        os.replace(tmp_dst, dst)
      except Exception:
        if tmp_dst.exists():
          tmp_dst.unlink()
        raise
      replaced_count += 1

      def _rollback_file(target: Path = dst, had_prev: bool = existed, bak: Path = bak_copy) -> None:
        if had_prev and bak.is_file():
          target.parent.mkdir(parents=True, exist_ok=True)
          shutil.copy2(bak, target)
        elif target.is_file():
          target.unlink()

      rollback_actions.append(_rollback_file)

    # 3. 清理旧清单中存在、新清单中已移除的过期程序文件（严格避开受保护路径与 ui/dist/）
    if old_manifest:
      new_set = set(new_manifest)
      for rel in old_manifest:
        if rel in new_set or rel.startswith("ui/dist/") or rel in _METADATA_FILES:
          continue
        if not is_safe_rel_path(rel) or is_protected_rel_path(rel):
          continue
        target = root_dir / rel
        if not target.is_file() or not _is_strictly_inside(target, root_dir):
          continue
        bak_del = old_deleted_bak / rel
        bak_del.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(target), str(bak_del))
        deleted_count += 1

        def _restore_deleted(orig: Path = target, bak: Path = bak_del) -> None:
          if bak.is_file():
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(bak), str(orig))

        rollback_actions.append(_restore_deleted)

    # 4. 最后原子提交 release.json 与 release_manifest.json 并对齐桌面外壳时间戳
    for meta_name in (RELEASE_INFO_FILE, RELEASE_MANIFEST_FILE):
      src = staging_dir / meta_name
      dst = root_dir / meta_name
      existed = dst.is_file()
      bak_copy = old_files_bak / meta_name
      if existed:
        bak_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dst, bak_copy)
      tmp_dst = dst.with_name(dst.name + ".upd_tmp")
      shutil.copy2(src, tmp_dst)
      try:
        os.replace(tmp_dst, dst)
      except Exception:
        if tmp_dst.exists():
          tmp_dst.unlink()
        raise

      def _rollback_meta(target: Path = dst, had_prev: bool = existed, bak: Path = bak_copy) -> None:
        if had_prev and bak.is_file():
          shutil.copy2(bak, target)
        elif target.is_file():
          target.unlink()

      rollback_actions.append(_rollback_meta)

    _align_host_timestamps(root_dir)
  except Exception:
    for undo in reversed(rollback_actions):
      try:
        undo()
      except Exception:
        pass
    raise

  req_after = (root_dir / "requirements.txt").read_bytes().replace(b"\r\n", b"\n") if (root_dir / "requirements.txt").is_file() else b""
  return {
    "replaced_count": replaced_count,
    "deleted_count": deleted_count,
    "req_changed": req_before != req_after,
  }


def run_release_update_pipeline(
  root: str,
  wait_pid: int,
  log_file: str,
  *,
  reporter: Any | None = None,
  hide_windows: bool = False,
  echo_stdout: bool = True,
  wait_for_exit_fn: Callable[..., None] | None = None,
  emit_log_fn: Callable[[str], None] | None = None,
) -> str:
  """执行正式发布版完整 6 步更新流程，返回更新后的版本标签。"""
  root_path = Path(os.path.abspath(root))
  current_stage = "wait_exit"

  def emit_log(msg: str) -> None:
    if emit_log_fn is not None:
      emit_log_fn(msg)
    elif reporter is not None:
      reporter.log(f"[{time.strftime('%H:%M:%S')}] {msg}")
    elif echo_stdout and sys.stdout is not None:
      print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

  def stage(key: str, status: str, detail: str = "") -> None:
    nonlocal current_stage
    if status == "running":
      current_stage = key
    if reporter is not None:
      reporter.stage(key, status, detail)

  def check_cancel() -> None:
    if reporter is not None and reporter.is_cancelled():
      raise InterruptedError("用户取消更新")

  def status_text(msg: str) -> None:
    if reporter is not None:
      reporter.status(msg)

  try:
    emit_log("=== PhanesDB 正式版更新开始 ===")
    local_info = load_release_info(str(root_path))
    if local_info is None:
      raise RuntimeError("当前目录缺少有效的 release.json，无法执行正式版更新。")
    local_ver = str(local_info.get("version") or "")
    local_tag = str(local_info.get("tag") or local_ver)
    local_repo = str(local_info["repo"])
    local_py = parse_python_minor(str(local_info.get("python_version") or "")) or f"{sys.version_info.major}.{sys.version_info.minor}"

    # 1. 等待旧主进程退出
    stage("wait_exit", "running")
    if wait_pid > 0 and wait_for_exit_fn is not None:
      wait_for_exit_fn(
        wait_pid,
        log_file=log_file,
        log_cb=emit_log,
        is_cancelled=(reporter.is_cancelled if reporter is not None else None),
      )
      stage("wait_exit", "done")
    else:
      emit_log("无需等待旧进程，直接开始更新。")
      stage("wait_exit", "skipped", "无需等待")

    check_cancel()

    # 2. 检查最新正式版本并下载/校验/原子替换轻量更新包
    stage("pull_code", "running")
    bundle = fetch_latest_release_bundle(str(root_path), timeout=15.0)
    remote_ver = str(bundle.get("remote_version") or "")
    remote_tag = str(bundle.get("remote_tag") or local_tag)
    assets = bundle.get("assets") or {}
    req_changed = False
    update_version = local_tag

    if not remote_ver or not is_newer_version(remote_ver, local_ver):
      emit_log(f"当前已是最新正式版 {local_tag}。")
      stage("pull_code", "done", f"已是 {local_tag}")
    else:
      if bundle.get("requires_full_package"):
        raise RuntimeError(
          f"新版本 {remote_tag} 需要更新运行环境（请前往发布页下载完整安装包升级）：{bundle.get('release_url') or ''}"
        )
      patch_name = str(assets.get("patch_name") or "")
      patch_url = str(assets.get("patch_url") or "")
      checksums_url = str(assets.get("checksums_url") or "")
      if not patch_name or not patch_url or not checksums_url:
        raise RuntimeError(f"新版本 {remote_tag} 缺少轻量更新包或校验清单，请前往发布页下载完整包。")

      opener = build_github_opener(str(root_path))
      work_dir = root_path / f".phanes_upd_{os.getpid()}_{int(time.time())}"
      try:
        checksums_path = work_dir / "SHA256SUMS.txt"
        patch_path = work_dir / patch_name
        staging_dir = work_dir / "staging"
        backup_dir = work_dir / "backup"

        emit_log(f"正在获取 {remote_tag} 校验清单...")
        _download_github_file(
          opener, checksums_url, checksums_path,
          max_bytes=_MAX_CHECKSUMS_BYTES, timeout=30.0,
          log_cb=emit_log, is_cancelled=(reporter.is_cancelled if reporter is not None else None),
          label="校验清单",
        )
        sums = parse_sha256sums(checksums_path.read_text(encoding="utf-8"))
        expected_sha = sums.get(patch_name, "")
        if not expected_sha:
          raise RuntimeError(f"校验清单中未找到 {patch_name} 的校验值。")

        emit_log(f"正在下载轻量更新包 {patch_name} ...")
        _download_github_file(
          opener, patch_url, patch_path,
          max_bytes=_MAX_PATCH_BYTES, timeout=180.0,
          log_cb=emit_log, is_cancelled=(reporter.is_cancelled if reporter is not None else None),
          label="更新包",
        )
        check_cancel()

        emit_log("正在校验更新包完整性与安全性...")
        extracted = verify_and_extract_patch_zip(
          patch_path, staging_dir,
          expected_sha256=expected_sha,
          expected_repo=local_repo,
          local_python_minor=local_py,
        )
        old_manifest = load_release_manifest(str(root_path))
        emit_log("正在安全替换程序文件与预构建界面...")
        apply_res = apply_staged_release(
          root_path, staging_dir,
          old_manifest=old_manifest,
          new_manifest=extracted["manifest_files"],
          backup_dir=backup_dir,
        )
        req_changed = bool(apply_res["req_changed"])
        update_version = remote_tag
        emit_log(
          f"已应用 {remote_tag}（更新 {apply_res['replaced_count']} 个文件，清理 {apply_res['deleted_count']} 个过期文件）。"
        )
        stage("pull_code", "done", f"已同步 {remote_tag}")
      finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    check_cancel()

    from tools.bootstrap import (
      check_environment_ready,
      refresh_autostart_if_enabled,
      save_bootstrap_stamp,
      sync_python_requirements,
    )

    capture_ctx_factory = nullcontext
    if hide_windows:
      try:
        from tools.host_compiler import capture_subprocess_output

        capture_ctx_factory = lambda: capture_subprocess_output(True, hide_window=True)
      except ImportError:
        capture_ctx_factory = nullcontext

    env_status = check_environment_ready(str(root_path)) if callable(check_environment_ready) else {}
    missing_items = set(env_status.get("missing") or [])
    with capture_ctx_factory():
      # 3. 同步 Python 依赖（无变更且环境就绪时跳过）
      need_pip_sync = req_changed or bool({"venv", "python_deps"} & missing_items)
      stage("sync_deps", "running")
      if need_pip_sync:
        sync_python_requirements(str(root_path), force=req_changed, log_cb=emit_log)
        stage("sync_deps", "done")
      else:
        emit_log("Python 运行依赖无变更，跳过同步。")
        stage("sync_deps", "skipped", "无需更新")

    check_cancel()

    # 4 & 5. 正式版已随更新包提供预构建界面与桌面外壳，绝不触发 npm / csc
    stage("build_ui", "skipped", "已随包提供")
    emit_log("正式版已包含预构建前端界面，跳过本地打包。")
    stage("build_host", "skipped", "已随包提供")
    emit_log("正式版已包含预编译桌面外壳，跳过本地编译。")

    check_cancel()

    # 6. 执行增量数据迁移脚本
    stage("migrate", "running")
    from tools.migrations.runner import run_pending_migrations

    ts_stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    update_id = f"{ts_stamp}_{update_version}" if update_version else ts_stamp
    emit_log("检查并执行待运行的数据迁移脚本...")
    mig_res = run_pending_migrations(
      str(root_path),
      progress_cb=lambda m: emit_log(f"[迁移] {m}"),
      update_version=update_version,
      update_id=update_id,
    )
    applied_list = mig_res.get("applied") if isinstance(mig_res, dict) else []
    refresh_autostart_if_enabled(str(root_path), log_cb=emit_log)
    save_bootstrap_stamp(str(root_path))

    if applied_list:
      stage("migrate", "done", f"已迁移 {len(applied_list)} 项")
    else:
      stage("migrate", "skipped", "无需迁移")

    emit_log("=== 正式版更新与数据迁移全部完成 ===")
    status_text("更新完成")
    if reporter is not None:
      reporter.done(update_version)
    return update_version
  except InterruptedError:
    emit_log("[更新已取消] 用户主动关闭了更新窗口。")
    raise
  except Exception as ex:
    emit_log(f"[更新失败] {ex}")
    emit_log(f"完整日志已保存至: {log_file}")
    if reporter is not None:
      reporter.failed(str(ex), current_stage)
    raise
