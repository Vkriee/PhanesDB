"""
迁移 022：清理 Pixiv 额外收藏夹与 Twitter 旧版 Likes 账号/历史备份配置。

处理范围：
- `plugins/pixiv/config.json`：移除 `targets.bookmark_uids`；
- `plugins/twitter/config.json`：
  - 移除 `targets.likes` 与 `targets.saved_medias_backup`；
  - 若原 `targets.likes` 非空且 `auth.account_name` 留空，将首个有效句柄迁移至 `auth.account_name`，并确保 `crawler.crawl_likes = True`；
  - 若原 `targets.likes` 显式为空列表且未配置 `crawler.crawl_likes`，设为 `False` 以保持既有行为；
- 写入前调用 `create_migration_backup()` 备份受影响文件至 `data/migration_backups/`，再原子替换落盘；
- 严格幂等：无受影响文件时直接跳过，不产生多余备份。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

_X_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:x|twitter)\.com/([^/?#\s]+)", re.IGNORECASE)
_RESERVED_X_PATHS = frozenset({"home", "explore", "i", "search", "notifications", "messages"})


def _normalize_x_handle(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or text.startswith("#"):
        return ""
    m = _X_URL_RE.match(text)
    if m:
        text = m.group(1)
    text = text.lstrip("@").strip().strip("/")
    if not text or text.lower() in _RESERVED_X_PATHS:
        return ""
    return text


def _extract_valid_handles(raw_likes: Any) -> list[str]:
    if isinstance(raw_likes, str):
        items: list[Any] = re.split(r"[\r\n,;，；\s]+", raw_likes)
    elif isinstance(raw_likes, list):
        items = raw_likes
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        h = _normalize_x_handle(item)
        if h and h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    return out


def migrate(
    project_root: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    root = os.path.abspath(project_root)
    plugins_dir = os.path.join(root, "plugins")
    if not os.path.isdir(plugins_dir):
        return {"cleaned": 0, "backup_dir": None, "skipped": True, "files": []}

    affected: list[tuple[str, str, dict[str, Any]]] = []

    for plugin_id, obsolete_keys in (
        ("pixiv", ("bookmark_uids",)),
        ("twitter", ("likes", "saved_medias_backup")),
    ):
        cfg_path = os.path.join(plugins_dir, plugin_id, "config.json")
        if not os.path.isfile(cfg_path):
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        targets = data.get("targets")
        if isinstance(targets, dict) and any(k in targets for k in obsolete_keys):
            affected.append((plugin_id, cfg_path, data))

    if not affected:
        return {"cleaned": 0, "backup_dir": None, "skipped": True, "files": []}

    from tools.migrations.runner import create_migration_backup

    backup_dir = create_migration_backup(
        root,
        "022_cleanup_pixiv_twitter_targets",
        [p for _, p, _ in affected],
    )

    cleaned_rel: list[str] = []
    for plugin_id, cfg_path, data in affected:
        targets = data.get("targets")
        if plugin_id == "pixiv" and isinstance(targets, dict):
            targets.pop("bookmark_uids", None)
        elif plugin_id == "twitter" and isinstance(targets, dict):
            has_old_likes = "likes" in targets
            old_likes = targets.pop("likes", None)
            targets.pop("saved_medias_backup", None)

            if has_old_likes:
                valid_handles = _extract_valid_handles(old_likes)
                crawler = data.get("crawler")
                if not isinstance(crawler, dict):
                    crawler = {}
                    data["crawler"] = crawler
                if "crawl_likes" not in crawler:
                    crawler["crawl_likes"] = bool(valid_handles)
                if valid_handles:
                    auth = data.get("auth")
                    if not isinstance(auth, dict):
                        auth = {}
                        data["auth"] = auth
                    if not str(auth.get("account_name") or "").strip():
                        auth["account_name"] = valid_handles[0]

        tmp_path = f"{cfg_path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, cfg_path)
        cleaned_rel.append(os.path.relpath(cfg_path, root).replace("\\", "/"))

    if progress_cb:
        progress_cb(f"已清理 {len(cleaned_rel)} 份插件配置中的废弃目标列表项。")

    return {
        "cleaned": len(cleaned_rel),
        "backup_dir": backup_dir,
        "skipped": False,
        "files": cleaned_rel,
    }
