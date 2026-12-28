from __future__ import annotations

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS creators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL DEFAULT '',
    handle TEXT NOT NULL COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    external_urls_json TEXT NOT NULL DEFAULT '[]',
    avatar_url TEXT NOT NULL DEFAULT '',
    avatar_rel_path TEXT NOT NULL DEFAULT '',
    banner_url TEXT NOT NULL DEFAULT '',
    banner_rel_path TEXT NOT NULL DEFAULT '',
    followers_count INTEGER NOT NULL DEFAULT 0,
    following_count INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 0,
    work_count INTEGER NOT NULL DEFAULT 0,
    photo_count INTEGER NOT NULL DEFAULT 0,
    video_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    latest_published_at INTEGER NOT NULL DEFAULT 0,
    latest_crawled_at INTEGER NOT NULL DEFAULT 0,
    folder_rel_path TEXT NOT NULL DEFAULT '',
    group_name TEXT NOT NULL DEFAULT '',
    group_type TEXT NOT NULL DEFAULT '',
    favcat INTEGER NOT NULL DEFAULT -1,
    favcat_name TEXT NOT NULL DEFAULT '',
    raw_profile_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL DEFAULT 0,
    trashed_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, handle)
);

CREATE INDEX IF NOT EXISTS idx_creators_source_works ON creators(source, work_count DESC);
CREATE INDEX IF NOT EXISTS idx_creators_source_pub ON creators(source, latest_published_at DESC, work_count DESC);
CREATE INDEX IF NOT EXISTS idx_creators_source_crawled ON creators(source, latest_crawled_at DESC, work_count DESC);
CREATE INDEX IF NOT EXISTS idx_creators_trashed ON creators(trashed_at) WHERE trashed_at > 0;

CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    work_id TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    author_external_id TEXT NOT NULL DEFAULT '',
    author_handle TEXT NOT NULL DEFAULT '',
    author_name TEXT NOT NULL DEFAULT '',
    author_avatar_url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    content_text TEXT NOT NULL DEFAULT '',
    expanded_urls_json TEXT NOT NULL DEFAULT '[]',
    lang TEXT NOT NULL DEFAULT '',
    reply_count INTEGER NOT NULL DEFAULT 0,
    retweet_count INTEGER NOT NULL DEFAULT 0,
    like_count INTEGER NOT NULL DEFAULT 0,
    bookmark_count INTEGER NOT NULL DEFAULT 0,
    view_count INTEGER NOT NULL DEFAULT 0,
    is_retweet INTEGER NOT NULL DEFAULT 0,
    quoted_work_id TEXT NOT NULL DEFAULT '',
    is_sensitive INTEGER NOT NULL DEFAULT 0,
    is_favorite INTEGER NOT NULL DEFAULT 0,
    favorited_at INTEGER NOT NULL DEFAULT 0,
    published_at INTEGER NOT NULL DEFAULT 0,
    crawled_at INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 1,
    has_video INTEGER NOT NULL DEFAULT 0,
    cover_rel_path TEXT NOT NULL DEFAULT '',
    cover_type TEXT NOT NULL DEFAULT 'image',
    cover_width INTEGER NOT NULL DEFAULT 1000,
    cover_height INTEGER NOT NULL DEFAULT 1000,
    cover_duration_ms INTEGER NOT NULL DEFAULT 0,
    cover_file_size INTEGER NOT NULL DEFAULT 0,
    tags_json TEXT NOT NULL DEFAULT '[]',
    extra_metadata_json TEXT NOT NULL DEFAULT '{}',
    trashed_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, creator_id, work_id)
);

CREATE INDEX IF NOT EXISTS idx_works_creator_pub ON works(creator_id, published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_works_creator_pub_active ON works(creator_id, published_at DESC, id DESC) WHERE trashed_at = 0;
CREATE INDEX IF NOT EXISTS idx_works_creator_crawled ON works(creator_id, crawled_at DESC);
CREATE INDEX IF NOT EXISTS idx_works_creator_crawled_active ON works(creator_id, crawled_at DESC) WHERE trashed_at = 0;
CREATE INDEX IF NOT EXISTS idx_works_creator_workid ON works(creator_id, work_id ASC, id ASC);
CREATE INDEX IF NOT EXISTS idx_works_creator_likes ON works(creator_id, like_count DESC, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_works_fav_pub ON works(is_favorite, published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_works_source_workid ON works(source, work_id);
CREATE INDEX IF NOT EXISTS idx_works_pub ON works(published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_works_author ON works(author_handle COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_works_trashed ON works(trashed_at DESC, id DESC) WHERE trashed_at > 0;

CREATE TABLE IF NOT EXISTS media_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    media_index INTEGER NOT NULL DEFAULT 0,
    rel_path TEXT NOT NULL,
    original_url TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT 'image',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    bitrate INTEGER NOT NULL DEFAULT 0,
    file_size INTEGER NOT NULL DEFAULT 0,
    file_mtime INTEGER NOT NULL DEFAULT 0,
    alt_text TEXT NOT NULL DEFAULT '',
    UNIQUE(work_id, media_index)
);

CREATE INDEX IF NOT EXISTS idx_media_rel_path ON media_files(rel_path);
CREATE INDEX IF NOT EXISTS idx_media_alt_nonempty ON media_files(work_id, alt_text) WHERE alt_text != '';

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE,
    translated_name TEXT NOT NULL DEFAULT '',
    namespace TEXT NOT NULL DEFAULT 'hashtag',
    UNIQUE(namespace, name)
);

CREATE TABLE IF NOT EXISTS work_tags (
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY(work_id, tag_id)
);

CREATE INDEX IF NOT EXISTS idx_work_tags_tag ON work_tags(tag_id, work_id);

CREATE VIRTUAL TABLE IF NOT EXISTS works_fts USING fts5(
    work_id_str,
    title,
    content_text,
    tags_text,
    author_text,
    creator_text,
    alt_text,
    tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS works_fts_short USING fts5(
    grams,
    tokenize='unicode61',
    detail=none
);

CREATE TABLE IF NOT EXISTS work_blacklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    work_id TEXT NOT NULL,
    creator_handle TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(source, work_id)
);

CREATE INDEX IF NOT EXISTS idx_work_blacklist_source_workid
    ON work_blacklist(source, work_id);

CREATE TABLE IF NOT EXISTS trash_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    work_row_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    group_key TEXT NOT NULL DEFAULT '',
    action_payload_json TEXT NOT NULL DEFAULT '{}',
    trashed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    UNIQUE(work_row_id)
);

CREATE INDEX IF NOT EXISTS idx_trash_items_expires
    ON trash_items(expires_at ASC);
CREATE INDEX IF NOT EXISTS idx_trash_items_trashed
    ON trash_items(trashed_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_trash_items_group
    ON trash_items(group_key) WHERE group_key != '';

CREATE TABLE IF NOT EXISTS trash_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    creator_id INTEGER NOT NULL UNIQUE REFERENCES creators(id) ON DELETE CASCADE,
    handle TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    folder_rel_path TEXT NOT NULL DEFAULT '',
    trashed_rel_path TEXT NOT NULL DEFAULT '',
    group_type TEXT NOT NULL DEFAULT '',
    favcat INTEGER NOT NULL DEFAULT -1,
    is_likes_folder INTEGER NOT NULL DEFAULT 0,
    online_unfavorite INTEGER NOT NULL DEFAULT 0,
    config_restore_json TEXT NOT NULL DEFAULT '',
    work_count INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 0,
    photo_count INTEGER NOT NULL DEFAULT 0,
    video_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    cover_work_row_id INTEGER NOT NULL DEFAULT 0,
    cover_rel_path TEXT NOT NULL DEFAULT '',
    trashed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trash_folders_expires
    ON trash_folders(expires_at ASC);
CREATE INDEX IF NOT EXISTS idx_trash_folders_trashed
    ON trash_folders(trashed_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS work_series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'llm',
    is_locked INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_work_series_creator
    ON work_series(creator_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS work_series_items (
    series_id INTEGER NOT NULL REFERENCES work_series(id) ON DELETE CASCADE,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    chapter_label TEXT NOT NULL DEFAULT '',
    added_at INTEGER NOT NULL,
    PRIMARY KEY (series_id, work_id),
    UNIQUE (work_id)
);

CREATE INDEX IF NOT EXISTS idx_work_series_items_series_order
    ON work_series_items(series_id, sort_order ASC, work_id ASC);

CREATE TABLE IF NOT EXISTS work_series_exclusions (
    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    work_id_a INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    work_id_b INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    reason TEXT NOT NULL DEFAULT 'manual_split',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (creator_id, work_id_a, work_id_b),
    CHECK (work_id_a < work_id_b)
);

CREATE INDEX IF NOT EXISTS idx_work_series_exclusions_creator
    ON work_series_exclusions(creator_id);

CREATE TABLE IF NOT EXISTS media_ai_state (
    media_id INTEGER PRIMARY KEY REFERENCES media_files(id) ON DELETE CASCADE,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    wd_done INTEGER NOT NULL DEFAULT 0,
    wd_model TEXT NOT NULL DEFAULT '',
    wd_precision TEXT NOT NULL DEFAULT '',
    wd14_rating_json TEXT NOT NULL DEFAULT '{}',
    face_done INTEGER NOT NULL DEFAULT 0,
    face_model TEXT NOT NULL DEFAULT '',
    rating_level TEXT NOT NULL DEFAULT '',
    rating_scores_json TEXT NOT NULL DEFAULT '{}',
    wd_error TEXT NOT NULL DEFAULT '',
    wd_error_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_media_ai_state_work
    ON media_ai_state(work_id);
CREATE INDEX IF NOT EXISTS idx_media_ai_state_models
    ON media_ai_state(wd_model, face_model);
CREATE INDEX IF NOT EXISTS idx_media_ai_state_wd_model_precision
    ON media_ai_state(wd_model, wd_precision);
CREATE INDEX IF NOT EXISTS idx_media_ai_state_wd_error
    ON media_ai_state(wd_error_at DESC, work_id) WHERE wd_error != '';

CREATE TABLE IF NOT EXISTS ai_work_tags (
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    tag_name TEXT NOT NULL COLLATE NOCASE,
    translated_name TEXT NOT NULL DEFAULT '',
    namespace TEXT NOT NULL DEFAULT 'general',
    tag_source TEXT NOT NULL DEFAULT 'wd14',
    score REAL NOT NULL DEFAULT 0.0,
    hit_pages INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (work_id, tag_name, tag_source)
);

CREATE INDEX IF NOT EXISTS idx_ai_work_tags_tag_score
    ON ai_work_tags(tag_name COLLATE NOCASE, score DESC, work_id);
CREATE INDEX IF NOT EXISTS idx_ai_work_tags_vocab_cover
    ON ai_work_tags(tag_name COLLATE NOCASE, score DESC, work_id, namespace);
CREATE INDEX IF NOT EXISTS idx_ai_work_tags_work
    ON ai_work_tags(work_id, score DESC);

CREATE TABLE IF NOT EXISTS ai_media_tags (
    media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    tag_name TEXT NOT NULL COLLATE NOCASE,
    score REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (media_id, tag_name)
);

CREATE INDEX IF NOT EXISTS idx_ai_media_tags_work_tag
    ON ai_media_tags(work_id, tag_name COLLATE NOCASE, score DESC);

CREATE TABLE IF NOT EXISTS work_ai_summary (
    work_id INTEGER PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
    rating_level TEXT NOT NULL DEFAULT '',
    rating_locked INTEGER NOT NULL DEFAULT 0,
    face_count INTEGER NOT NULL DEFAULT 0,
    tagged_media_count INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_work_ai_summary_rating
    ON work_ai_summary(rating_level, work_id);

CREATE TABLE IF NOT EXISTS media_faces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER NOT NULL REFERENCES media_files(id) ON DELETE CASCADE,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    face_index INTEGER NOT NULL DEFAULT 0,
    bbox_json TEXT NOT NULL DEFAULT '[]',
    score REAL NOT NULL DEFAULT 0.0,
    model_name TEXT NOT NULL DEFAULT '',
    person_id INTEGER DEFAULT NULL,
    created_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_media_faces_work
    ON media_faces(work_id);
CREATE INDEX IF NOT EXISTS idx_media_faces_media
    ON media_faces(media_id);
"""
