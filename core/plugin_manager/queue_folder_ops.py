"""按文件夹匹配移除待跑队列任务辅助"""

from __future__ import annotations

from typing import Any


def _extract_folder_match_criteria(creator_info: dict[str, Any]) -> tuple[int, set[str]]:
    try:
        cid = int(creator_info.get("creator_id") or creator_info.get("id") or 0)
    except (TypeError, ValueError):
        cid = 0
    raw_tokens: set[str] = set()
    for key in ("handle", "external_id"):
        val = str(creator_info.get(key) or "").strip().lstrip("@").lower()
        if val:
            raw_tokens.add(val)
    raw_favcat = creator_info.get("favcat")
    try:
        favcat = int(raw_favcat) if raw_favcat is not None and str(raw_favcat).strip() != "" else -1
    except (TypeError, ValueError):
        favcat = -1
    if favcat >= 0:
        raw_tokens.add(f"favcat_{favcat}")
        raw_tokens.add(str(favcat))
    return cid, raw_tokens


def task_matches_folder(task: Any, cid: int, raw_tokens: set[str]) -> bool:
    """判定待跑 CrawlTask 是否匹配目标文件夹标识集合。"""
    if cid > 0 and task.creator_id is not None and int(task.creator_id) == cid:
        return True
    if not task.is_single or not raw_tokens:
        return False
    cli_tok = str(task.cli_token or "").strip().lstrip("@").lower()
    if cli_tok and cli_tok in raw_tokens:
        return True
    if ":" in cli_tok and cli_tok.split(":", 1)[1].strip() in raw_tokens:
        return True
    dedup = str(task.dedup_key or "").strip().lower()
    if dedup and dedup in raw_tokens:
        return True
    if ":" in dedup and dedup.split(":", 1)[1].strip().lstrip("@") in raw_tokens:
        return True
    return False


async def remove_folder_tasks_from_plugin(
    manager: Any,
    plugin_id: str,
    creator_info: dict[str, Any],
) -> list[dict[str, Any]]:
    """从插件待跑队列中自动移除匹配指定文件夹（creator_id/handle/external_id/favcat）的排队任务。"""
    plugin = manager.plugins.get(plugin_id)
    if plugin is None or not isinstance(creator_info, dict):
        return []
    cid, raw_tokens = _extract_folder_match_criteria(creator_info)

    removed_list: list[dict[str, Any]] = []
    lock = manager._get_queue_lock(plugin.id)
    async with lock:
        for inst in list(plugin.instances.values()):
            if not inst.task_queue:
                continue
            kept: list[Any] = []
            inst_removed: list[Any] = []
            for task in inst.task_queue:
                if task_matches_folder(task, cid, raw_tokens):
                    inst_removed.append(task)
                else:
                    kept.append(task)
            if inst_removed:
                inst.task_queue[:] = kept
                manager.sync_instance_queue_status(plugin, inst)
                for rt in inst_removed:
                    removed_list.append(rt.to_dict())
                    manager._append_log(
                        plugin,
                        "INFO",
                        f"文件夹移入回收站，已自动移除排队任务: {rt.display_label}",
                        instance=inst,
                    )
                manager._emit_ws("plugin_status", plugin.id, inst.status, instance_id=inst.instance_id)
    return removed_list
