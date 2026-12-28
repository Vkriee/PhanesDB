# @role: 自然语言转标签搜图子包入口，导出词库索引、布尔构造器与多轮 Tool Calling Agent 服务
"""PhanesDB 自然语言转标签搜图子包（Tool Calling + 词库白名单硬校验）。"""

from __future__ import annotations

from .agent import (
    MAX_TOOL_ROUNDS,
    NlTagSearchError,
    NlTagSearchResult,
    NlTagSearchService,
    SEARCH_TAGS_TOOL_SCHEMA,
    SYSTEM_PROMPT,
    resolve_nl_search_config,
)
from .query_builder import (
    ValidatedTagGroup,
    ValidationResult,
    build_boolean_query,
    parse_and_validate_tag_groups,
    quote_tag_token,
)
from .vocab import (
    TagVocabEntry,
    TagVocabIndex,
    TagVocabSnapshot,
    load_structured_tag_categories,
)

__all__ = [
    "MAX_TOOL_ROUNDS",
    "NlTagSearchError",
    "NlTagSearchResult",
    "NlTagSearchService",
    "SEARCH_TAGS_TOOL_SCHEMA",
    "SYSTEM_PROMPT",
    "TagVocabEntry",
    "TagVocabIndex",
    "TagVocabSnapshot",
    "ValidatedTagGroup",
    "ValidationResult",
    "build_boolean_query",
    "load_structured_tag_categories",
    "parse_and_validate_tag_groups",
    "quote_tag_token",
    "resolve_nl_search_config",
]
