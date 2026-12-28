from __future__ import annotations
import os
import re
from typing import Any
from ..media_probe import classify_media_ext
from ..tag_dict import default_tag_dict
from .search_expr import VALID_RATING_LEVELS, can_match_source, parse_search_query

# 匹配存量目录末尾 (xid)，例如"(@emyo27)(emyo27)"
_FOLDER_XID_RE = re.compile(r"\(([^()]+)\)$")
# 匹配 Pixiv 文件名 "{pid}_p{index}.{ext}"
_PIXIV_FILENAME_RE = re.compile(r"^(\d+)_p(\d+)\.([A-Za-z0-9]+)$")
# 匹配媒体文件名 "{entryId}-{index}.{ext}"
_WORK_FILENAME_RE = re.compile(r"^(.+?)-(\d+)\.([A-Za-z0-9]+)$")
# 匹配伴随音频文件名 "{work_id}-audio.{mp3|m4a}"
_AUDIO_FILENAME_RE = re.compile(r"^(.+?)-audio\.(mp3|m4a)$", re.IGNORECASE)

CURRENT_SCHEMA_VERSION = 16
GALLERY_SORT_VALUES: tuple[str, ...] = (
    "published_desc",
    "crawled_desc",
    "works_desc",
    "name_asc",
)


def normalize_gallery_sort_by(value: str | None) -> str:
    """规范化图库画师排序键；兼容旧值 updated_desc -> crawled_desc，未知值回退 works_desc。"""
    raw = str(value or "").strip().lower()
    if raw == "updated_desc":
        return "crawled_desc"
    if raw in GALLERY_SORT_VALUES:
        return raw
    return "works_desc"


_AUTHOR_TAG_NAMESPACES = ("artist", "cosplayer", "group")
_SHORT_RUN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def build_short_fts_grams(*texts: str) -> str:
    """
    提取 1~2 字短词索引所需的去重 1-gram 与 2-gram（供 works_fts_short 毫秒级检索）。
    按 unicode61 词元边界切分，与 FTS5 unicode61 分词器保持完全一致。
    """
    grams: set[str] = set()
    for raw in texts:
        if not raw:
            continue
        low = str(raw).lower()
        for seg in _SHORT_RUN_RE.findall(low):
            n = len(seg)
            if n == 0:
                continue
            for ch in seg:
                grams.add(ch)
            if n >= 2:
                for i in range(n - 1):
                    grams.add(seg[i : i + 2])
    return " ".join(grams)

# Twitter Snowflake 纪元 (2010-11-04 01:42:54.657 UTC)
_TWITTER_EPOCH_MS = 1288834974657

# 常见 ACGN / 插画标签内置多语译名映射（若平台未提供 translated_name 时自动补全，方便中日英跨语言搜索）
BUILTIN_TAG_TRANSLATIONS: dict[str, str] = {
    "オリジナル": "原创",
    "original": "原创",
    "魔女": "Witch",
    "白髪": "银发",
    "銀髪": "银发",
    "黒髪": "黑发",
    "金髪": "金发",
    "赤目": "红瞳",
    "青目": "蓝瞳",
    "図書館": "书库",
    "厚塗り": "厚涂",
    "落書き": "涂鸦",
    "らくがき": "涂鸦",
    "rkgk": "涂鸦",
    "イラスト": "插画",
    "illustration": "插画",
    "女の子": "少女",
    "ケモミミ": "兽耳",
    "猫耳": "猫耳",
    "狐耳": "狐耳",
    "メイド": "女仆",
    "水着": "泳装",
    "制服": "制服",
    "眼鏡": "眼镜",
    "百合": "百合",
    "風景": "风景",
    "背景": "背景",
    "星空": "星空",
    "夜景": "夜景",
    "カフェ": "咖啡馆",
    "秋色": "秋色",
    "原神": "Genshin",
    "genshinimpact": "原神",
    "ブルアカ": "蔚蓝档案",
    "ブルーアーカイブ": "蔚蓝档案",
    "bluearchive": "蔚蓝档案",
    "崩壊スターレイル": "崩坏：星穹铁道",
    "スターレイル": "星穹铁道",
    "honkaistarrail": "星穹铁道",
    "ゼンゼロ": "绝区零",
    "ゼンレスゾーンゼロ": "绝区零",
    "zzz": "绝区零",
    "アークナイツ": "明日方舟",
    "明日方舟": "Arknights",
    "arknights": "明日方舟",
    "学マス": "学园偶像大师",
    "初音ミク": "初音未来",
    "fgo": "Fate/GrandOrder",
    "鳴潮": "鸣潮",
    "鸣潮": "WutheringWaves",
    "vtuber": "虚拟主播",
    "hololive": "Hololive",
    "触手": "tentacle",
    "tentacle": "触手",
    "tentacles": "触手",
    "モンスター娘": "魔物娘",
}


def twitter_snowflake_to_unix(work_id: str) -> int | None:
    """从 Twitter 64 位 Snowflake 推文 ID 精确还原原始发布 Unix 秒级时间戳。"""
    if not work_id or not work_id.isdigit():
        return None
    try:
        val = int(work_id)
        # 2010 年底之后的有效 Snowflake ID 范围校验
        if val < 20_000_000_000_000:
            return None
        ts_ms = (val >> 22) + _TWITTER_EPOCH_MS
        # 合理时间范围: 2010 ~ 2100
        if 1288834974 <= (ts_ms // 1000) <= 4102444800:
            return int(ts_ms // 1000)
    except ValueError:
        pass
    return None


def parse_creator_folder_name(folder_name: str) -> tuple[str, str]:
    """
    从目录名解析 (handle, display_name)：
    - "示例画师(example_user)" -> ("example_user", "示例画师")
    - "(@emyo27)(emyo27)"           -> ("emyo27", "emyo27")
    - "MaidCode1023"                -> ("MaidCode1023", "MaidCode1023")
    """
    m = _FOLDER_XID_RE.search(folder_name)
    if not m:
        clean = folder_name.strip()
        return clean, clean
    handle = m.group(1).strip()
    prefix = folder_name[: m.start()].strip()
    if not prefix or prefix.lower() in (f"(@{handle.lower()})", f"@{handle.lower()}", f"({handle.lower()})"):
        return handle, handle
    return handle, prefix


def parse_media_filename(filename: str) -> tuple[str, int] | None:
    """解析 '{pid}_p{index}.{ext}' 或 '{work_id}-{index}.{ext}'；若无序号后缀则按单文件作品 (stem, 0) 处理。"""
    if filename.endswith(".part") or filename.startswith("."):
        return None
    mtype = classify_media_ext(filename)
    if mtype is None:
        return None
    mp = _PIXIV_FILENAME_RE.match(filename)
    if mp:
        return mp.group(1), int(mp.group(2))
    m = _WORK_FILENAME_RE.match(filename)
    if m:
        return m.group(1), int(m.group(2))
    stem = os.path.splitext(filename)[0]
    return (stem, 0) if stem else None


def parse_audio_filename(filename: str) -> tuple[str, str] | None:
    """解析伴随音频文件名 '{work_id}-audio.{mp3|m4a}'，返回 (work_id, ext) 或 None。"""
    if not filename or filename.endswith(".part") or filename.startswith("."):
        return None
    m = _AUDIO_FILENAME_RE.match(filename)
    if not m:
        return None
    wid = m.group(1).strip()
    return (wid, m.group(2).lower()) if wid else None


def resolve_tag_translation(tag_name: str, provided_translation: str = "") -> str:
    clean = tag_name.lstrip("#").strip()
    parts: list[str] = []
    seen: set[str] = {clean.lower()} if clean else set()

    def _add_raw(raw_tr: str) -> None:
        for seg in str(raw_tr or "").split("/"):
            s = seg.strip()
            if s and s.lower() not in seen:
                parts.append(s)
                seen.add(s.lower())

    _add_raw(provided_translation)
    dict_tr = default_tag_dict().format_translated_name(clean, provided_translation)
    _add_raw(dict_tr)
    builtin_tr = BUILTIN_TAG_TRANSLATIONS.get(clean) or BUILTIN_TAG_TRANSLATIONS.get(clean.lower()) or ""
    _add_raw(builtin_tr)
    return " / ".join(parts)


def build_media_type_sql(
    media_type: str | None,
    *,
    supports_post_type_filter: bool = False,
) -> str | None:
    """将 media_type 过滤参数编译为 works 表的 SQL WHERE 片段。

    支持伴随音频/post_type 的源启用 4 类 post_type（images / video / live_images / text）精细过滤，
    对缺失 post_type 的历史扫盘记录按 has_video 与伴随音频做兜底判定；
    其他站点保持原有 has_video / cover_type 过滤语义，零 JSON 解析开销。
    """
    mtype = str(media_type or "").strip().lower()
    if not mtype or mtype == "all":
        return None
    if mtype == "live_images":
        return (
            "(json_extract(w.extra_metadata_json, '$.post_type') = 'live_images' "
            "OR (w.has_video = 1 "
            "AND COALESCE(json_extract(w.extra_metadata_json, '$.post_type'), '') = '' "
            "AND COALESCE(json_extract(w.extra_metadata_json, '$.audio.rel_path'), '') != ''))"
        )
    if mtype == "text":
        return "json_extract(w.extra_metadata_json, '$.post_type') = 'text'"
    if supports_post_type_filter:
        if mtype == "video":
            return (
                "(w.has_video = 1 AND ("
                "json_extract(w.extra_metadata_json, '$.post_type') = 'video' "
                "OR (COALESCE(json_extract(w.extra_metadata_json, '$.post_type'), '') = '' "
                "AND COALESCE(json_extract(w.extra_metadata_json, '$.audio.rel_path'), '') = '')"
                "))"
            )
        if mtype in ("image", "images"):
            return (
                "(w.has_video = 0 AND ("
                "json_extract(w.extra_metadata_json, '$.post_type') = 'images' "
                "OR COALESCE(json_extract(w.extra_metadata_json, '$.post_type'), '') = ''"
                "))"
            )
    if mtype == "video":
        return "w.has_video = 1"
    if mtype in ("image", "images"):
        return "w.has_video = 0"
    if mtype == "gif":
        return "w.cover_type = 'gif'"
    return None




