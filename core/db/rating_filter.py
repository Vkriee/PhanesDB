# @role: 通用 5 级内容过滤允许集合与 SQL 过滤谓词模块
"""通用 5 级内容过滤允许集合与 SQL 过滤谓词模块。"""

from __future__ import annotations

ALL_CONTENT_FILTER_RATINGS: tuple[str, ...] = ("all_ages", "r15", "r18", "r18g", "unrated")
RATED_CONTENT_FILTER_LEVELS: tuple[str, ...] = ("all_ages", "r15", "r18", "r18g")
TEEN_MODE_ALLOWED_RATINGS: tuple[str, ...] = ("all_ages",)
TEEN_MODE_ALLOWED_SQL = "('all_ages')"
TEEN_MODE_RATING_INDEX = "idx_work_ai_summary_rating_work"

_ALL_RATINGS_SET: frozenset[str] = frozenset(ALL_CONTENT_FILTER_RATINGS)
_RATED_LEVELS_SET: frozenset[str] = frozenset(RATED_CONTENT_FILTER_LEVELS)
_TEEN_MODE_ALLOWED_SET: frozenset[str] = frozenset(TEEN_MODE_ALLOWED_RATINGS)


def _sql_in_list(values: list[str] | tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def normalize_content_filter_ratings(raw: object) -> list[str]:
    """规范化内容过滤允许集合，按规范顺序去重并保留显式空集合。"""
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return list(ALL_CONTENT_FILTER_RATINGS)
    selected: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            norm = item.strip().lower()
            if norm in _ALL_RATINGS_SET:
                selected.add(norm)
    return [r for r in ALL_CONTENT_FILTER_RATINGS if r in selected]


def resolve_effective_allowed_ratings(
    teen_mode: bool,
    selected_ratings: object,
) -> frozenset[str] | None:
    """解析运行时生效允许集合；全选 5 项返回 None（零 SQL 开销快路径）。"""
    if teen_mode is True:
        return _TEEN_MODE_ALLOWED_SET
    normalized = normalize_content_filter_ratings(selected_ratings)
    if len(normalized) == len(ALL_CONTENT_FILTER_RATINGS):
        return None
    return frozenset(normalized)


def is_rating_allowed(
    rating_level: str | None,
    allowed_ratings: frozenset[str] | None,
) -> bool:
    """判断给定分级是否允许在当前允许集合下展示。"""
    if allowed_ratings is None:
        return True
    if not allowed_ratings:
        return False
    lvl = rating_level.strip().lower() if isinstance(rating_level, str) else ""
    if lvl in _RATED_LEVELS_SET:
        return lvl in allowed_ratings
    return "unrated" in allowed_ratings


def rating_filter_exists_clause(
    allowed_ratings: frozenset[str] | None,
    work_id_expr: str = "w.id",
) -> str:
    """构造分页流/检索查询使用的通用内容过滤 EXISTS/NOT EXISTS 索引谓词。"""
    if allowed_ratings is None:
        return ""
    if not allowed_ratings:
        return "1 = 0"
    if "unrated" not in allowed_ratings:
        incl = [r for r in RATED_CONTENT_FILTER_LEVELS if r in allowed_ratings]
        if not incl:
            return "1 = 0"
        return (
            "EXISTS (SELECT 1 FROM work_ai_summary was_rf "
            f"WHERE was_rf.work_id = {work_id_expr} "
            f"AND was_rf.rating_level IN {_sql_in_list(incl)})"
        )
    excl = [r for r in RATED_CONTENT_FILTER_LEVELS if r not in allowed_ratings]
    if not excl:
        return ""
    return (
        "NOT EXISTS (SELECT 1 FROM work_ai_summary was_rf "
        f"WHERE was_rf.work_id = {work_id_expr} "
        f"AND was_rf.rating_level IN {_sql_in_list(excl)})"
    )


def rating_filter_join_and_where(
    allowed_ratings: frozenset[str] | None,
    work_id_expr: str = "w.id",
    alias: str = "was_rf",
) -> tuple[str, str]:
    """构造聚合查询使用的通用内容过滤 (join_sql, where_sql) 子句对。"""
    if allowed_ratings is None:
        return ("", "")
    if not allowed_ratings:
        return ("", "1 = 0")
    if "unrated" not in allowed_ratings:
        incl = [r for r in RATED_CONTENT_FILTER_LEVELS if r in allowed_ratings]
        if not incl:
            return ("", "1 = 0")
        return (
            f"INNER JOIN work_ai_summary {alias} "
            f"ON {alias}.work_id = {work_id_expr} "
            f"AND {alias}.rating_level IN {_sql_in_list(incl)}",
            "",
        )
    excl = [r for r in RATED_CONTENT_FILTER_LEVELS if r not in allowed_ratings]
    if not excl:
        return ("", "")
    return (
        "",
        f"NOT EXISTS (SELECT 1 FROM work_ai_summary {alias} "
        f"WHERE {alias}.work_id = {work_id_expr} "
        f"AND {alias}.rating_level IN {_sql_in_list(excl)})",
    )


def rating_filter_rating_expr_clause(
    allowed_ratings: frozenset[str] | None,
    rating_expr: str = "was.rating_level",
) -> str:
    """构造已关联 work_ai_summary 时的通用内容过滤条件表达式。"""
    if allowed_ratings is None:
        return ""
    if not allowed_ratings:
        return "1 = 0"
    if "unrated" not in allowed_ratings:
        incl = [r for r in RATED_CONTENT_FILTER_LEVELS if r in allowed_ratings]
        if not incl:
            return "1 = 0"
        return f"{rating_expr} IN {_sql_in_list(incl)}"
    excl = [r for r in RATED_CONTENT_FILTER_LEVELS if r not in allowed_ratings]
    if not excl:
        return ""
    return f"({rating_expr} IS NULL OR {rating_expr} NOT IN {_sql_in_list(excl)})"


# 兼容 shim（供 F2 过渡前调用方不报错；统一收敛为仅 all_ages）
def is_rating_allowed_in_teen_mode(rating_level: str | None) -> bool:
    return is_rating_allowed(rating_level, _TEEN_MODE_ALLOWED_SET)


def teen_mode_exists_clause(work_id_expr: str = "w.id") -> str:
    return rating_filter_exists_clause(_TEEN_MODE_ALLOWED_SET, work_id_expr)


def teen_mode_join_clause(work_id_expr: str = "w.id", alias: str = "was_tm") -> str:
    return rating_filter_join_and_where(_TEEN_MODE_ALLOWED_SET, work_id_expr, alias)[0]


def teen_mode_rating_expr_clause(rating_expr: str = "was.rating_level") -> str:
    return rating_filter_rating_expr_clause(_TEEN_MODE_ALLOWED_SET, rating_expr)
