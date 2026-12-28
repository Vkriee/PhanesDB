# @role: 自然语言搜图标签分组白名单硬校验与 PhanesDB 布尔查询串构造器
"""自然语言搜图标签白名单校验与 PhanesDB 布尔搜索表达式构造器。"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from .vocab import TagVocabEntry, TagVocabSnapshot

_OR_SPLIT_RE = re.compile(r"\s+or\s+", re.IGNORECASE)


@dataclass(frozen=True)
class ValidatedTagGroup:
    """单个通过白名单硬校验的 OR 标签条件组。"""

    tags: tuple[str, ...]
    expr: str
    display_tags: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tags": list(self.tags),
            "expr": self.expr,
            "display_tags": [dict(t) for t in self.display_tags],
        }


@dataclass(frozen=True)
class ValidationResult:
    """LLM 标签数组白名单校验结果。"""

    groups: tuple[ValidatedTagGroup, ...] = ()
    dropped_tags: tuple[str, ...] = ()
    boolean_query: str = ""


def quote_tag_token(tag: str) -> str:
    """将单个标签编码为 `core/db/search_expr.py` 可精确解析的 `#tag` / `#"..."` 词元。"""
    clean = str(tag or "").strip()
    if not clean:
        return ""
    needs_quote = any(ch.isspace() or ch in '()\\"' for ch in clean) or clean.startswith("-")
    if not needs_quote:
        return f"#{clean}"
    escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
    return f'#"{escaped}"'


def build_boolean_query(groups: list[list[str]] | tuple[ValidatedTagGroup, ...]) -> str:
    """将 `(A OR B) AND C AND (D OR E)` 分组列表编码为 PhanesDB 标准布尔搜索串。"""
    clauses: list[str] = []
    for grp in groups:
        raw_tags = grp.tags if isinstance(grp, ValidatedTagGroup) else grp
        encoded = [quote_tag_token(t) for t in raw_tags if str(t or "").strip()]
        encoded = [tok for tok in encoded if tok]
        if not encoded:
            continue
        if len(encoded) == 1:
            clauses.append(encoded[0])
        else:
            clauses.append("(" + " OR ".join(encoded) + ")")
    return " ".join(clauses)


def parse_and_validate_tag_groups(
    raw_items: Any,
    vocab: TagVocabSnapshot,
) -> ValidationResult:
    """对 LLM 返回的 JSON 字符串数组执行严格本地词库白名单硬校验。

    规则：
    - 输入必须为字符串数组，绝不降级拆解任意自由文本。
    - 每个元素内按 ` or `（大小写不敏感）拆分，逐个在 `vocab` 中精确核对存在性（且 `count > 0`）。
    - 任何词库外幻觉标签一律记录至 `dropped_tags` 并自动剔除；全被剔除的空组自动丢弃。
    """
    if not isinstance(raw_items, list):
        raise ValueError("LLM 输出不是合法的 JSON 字符串数组")

    validated_groups: list[ValidatedTagGroup] = []
    seen_group_sigs: set[tuple[str, ...]] = set()
    dropped: list[str] = []
    seen_dropped: set[str] = set()

    for elem in raw_items:
        if not isinstance(elem, str):
            continue
        text = elem.strip()
        if not text:
            continue
        # 兼容模型偶尔给单个分组额外包了外层括号如 "(beach or ocean)"
        while len(text) >= 2 and text.startswith("(") and text.endswith(")"):
            inner = text[1:-1].strip()
            if inner.count("(") == inner.count(")"):
                text = inner
            else:
                break

        parts = _OR_SPLIT_RE.split(text)
        group_entries: list[TagVocabEntry] = []
        seen_in_group: set[str] = set()

        for part in parts:
            tok = part.strip()
            if not tok:
                continue
            entry = vocab.lookup_exact(tok)
            if entry is None:
                norm_drop = tok.lstrip("#").strip()
                if norm_drop and norm_drop.lower() not in seen_dropped:
                    seen_dropped.add(norm_drop.lower())
                    dropped.append(norm_drop)
                continue
            if entry.name_lower in seen_in_group:
                continue
            seen_in_group.add(entry.name_lower)
            group_entries.append(entry)

        if not group_entries:
            continue

        sig = tuple(sorted(e.name_lower for e in group_entries))
        if sig in seen_group_sigs:
            continue
        seen_group_sigs.add(sig)

        # 组内按热度降序展示，方便用户一眼看到最核心命中的标签
        group_entries.sort(key=lambda e: (-e.count, e.name_lower))
        tags_tuple = tuple(e.name for e in group_entries)
        display_tuple = tuple(
            {
                "name": e.name,
                "zh": e.translated_name,
                "count": e.count,
            }
            for e in group_entries
        )
        validated_groups.append(
            ValidatedTagGroup(
                tags=tags_tuple,
                expr=" or ".join(tags_tuple),
                display_tags=display_tuple,
            )
        )

    groups_tuple = tuple(validated_groups)
    return ValidationResult(
        groups=groups_tuple,
        dropped_tags=tuple(dropped),
        boolean_query=build_boolean_query(groups_tuple),
    )
