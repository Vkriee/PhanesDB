"""SQLite 3 (WAL) + FTS5 无损元数据库与多库联邦调度包 (core/db)。"""

from __future__ import annotations

from .capabilities import (
    DEFAULT_SOURCE_CAPABILITIES,
    SourceCapabilities,
    load_manifest_capabilities,
)
from .database import MediaDatabase
from .helpers import (
    BUILTIN_TAG_TRANSLATIONS,
    CURRENT_SCHEMA_VERSION,
    _AUTHOR_TAG_NAMESPACES,
    _FOLDER_XID_RE,
    _PIXIV_FILENAME_RE,
    _SHORT_RUN_RE,
    _TWITTER_EPOCH_MS,
    _WORK_FILENAME_RE,
    build_short_fts_grams,
    parse_creator_folder_name,
    parse_media_filename,
    parse_search_query,
    resolve_tag_translation,
    twitter_snowflake_to_unix,
)
from .hub import MultiSourceDatabaseHub, migrate_legacy_shared_db
from .schema import SCHEMA_SQL

__all__ = [
    "BUILTIN_TAG_TRANSLATIONS",
    "CURRENT_SCHEMA_VERSION",
    "DEFAULT_SOURCE_CAPABILITIES",
    "SCHEMA_SQL",
    "MediaDatabase",
    "MultiSourceDatabaseHub",
    "SourceCapabilities",
    "build_short_fts_grams",
    "load_manifest_capabilities",
    "migrate_legacy_shared_db",
    "parse_creator_folder_name",
    "parse_media_filename",
    "parse_search_query",
    "resolve_tag_translation",
    "twitter_snowflake_to_unix",
]
