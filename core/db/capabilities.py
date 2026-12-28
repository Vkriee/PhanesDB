"""数据源能力声明模型与 manifest 惰性加载器 (core/db/capabilities.py)。"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import json
import os
from typing import Any

from .helpers import twitter_snowflake_to_unix

_VALID_SCAN_MODES = frozenset({"standard", "flat", "two_level_gallery", "nested_gallery"})
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PLUGINS_DIR = os.path.join(_PROJECT_ROOT, "plugins")


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class SourceCapabilities:
    """由各插件 manifest.json 声明的数据源能力配置，供 core/db、plugin_manager 与 server 通用驱动。"""

    sort_order: int = 100
    work_noun: str = "作品"
    scan_mode: str = "standard"
    skip_eager_dimension_probe: bool = False
    work_as_folder: bool = False
    id_timestamp_codec: str | None = None
    work_url_templates: dict[str, Any] = field(default_factory=dict)
    supports_sidecar_audio: bool = False
    work_moves_across_creators: bool = False
    match_favorites_by_folder: bool = False
    favorites_subdir_name: str = ""
    gallery_order_by_favcat: bool = False
    unfavorite_cascades_favorite_folders: bool = False
    rating_hints: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_manifest(cls, manifest: dict[str, Any] | None) -> "SourceCapabilities":
        if not isinstance(manifest, dict):
            return DEFAULT_SOURCE_CAPABILITIES

        raw_mode = str(manifest.get("scan_mode") or "standard").strip().lower()
        scan_mode = raw_mode if raw_mode in _VALID_SCAN_MODES else "standard"

        raw_codec = str(manifest.get("id_timestamp_codec") or "").strip().lower()
        id_codec = raw_codec or None

        raw_tpls = manifest.get("work_url_templates")
        clean_tpls: dict[str, Any] = {}
        if isinstance(raw_tpls, dict):
            for k, v in raw_tpls.items():
                key = str(k or "").strip()
                if not key:
                    continue
                if key == "numeric_id_only":
                    clean_tpls[key] = bool(v)
                elif isinstance(v, str) and v.strip():
                    clean_tpls[key] = v.strip()

        raw_hints = manifest.get("rating_hints")
        clean_hints: dict[str, Any] = {}
        if isinstance(raw_hints, dict):
            dmr = raw_hints.get("default_min_rating")
            if isinstance(dmr, str) and dmr.strip():
                clean_hints["default_min_rating"] = dmr.strip().lower()
            raw_ov = raw_hints.get("category_overrides")
            if isinstance(raw_ov, dict):
                clean_ov: dict[str, str | None] = {}
                for k, v in raw_ov.items():
                    ck = str(k or "").strip().lower()
                    if not ck:
                        continue
                    if isinstance(v, str) and v.strip():
                        clean_ov[ck] = v.strip().lower()
                    else:
                        clean_ov[ck] = None
                if clean_ov:
                    clean_hints["category_overrides"] = clean_ov

        work_noun = str(manifest.get("work_noun") or "").strip() or "作品"
        favorites_subdir_name = str(manifest.get("favorites_subdir_name") or "").strip()

        return cls(
            sort_order=_safe_int(manifest.get("sort_order"), 100),
            work_noun=work_noun,
            scan_mode=scan_mode,
            skip_eager_dimension_probe=bool(manifest.get("skip_eager_dimension_probe", False)),
            work_as_folder=bool(manifest.get("work_as_folder", False)),
            id_timestamp_codec=id_codec,
            work_url_templates=clean_tpls,
            supports_sidecar_audio=bool(manifest.get("supports_sidecar_audio", False)),
            work_moves_across_creators=bool(manifest.get("work_moves_across_creators", False)),
            match_favorites_by_folder=bool(manifest.get("match_favorites_by_folder", False)),
            favorites_subdir_name=favorites_subdir_name,
            gallery_order_by_favcat=bool(manifest.get("gallery_order_by_favcat", False)),
            unfavorite_cascades_favorite_folders=bool(
                manifest.get("unfavorite_cascades_favorite_folders", False)
            ),
            rating_hints=clean_hints,
        )

    def decode_work_timestamp(self, work_id: str) -> int:
        """按声明的 id_timestamp_codec 还原作品发布 Unix 秒级时间戳（缺省返回 0）。"""
        if self.id_timestamp_codec == "snowflake":
            return int(twitter_snowflake_to_unix(work_id) or 0)
        return 0

    def format_work_url(
        self,
        work_id: str,
        *,
        author_handle: str = "",
        kind: str = "default",
    ) -> str:
        """按声明的 work_url_templates 渲染作品外链；模板缺失或格式错误时安全返回空字符串。"""
        wid = str(work_id or "").strip()
        if not wid or not self.work_url_templates:
            return ""
        if bool(self.work_url_templates.get("numeric_id_only", False)) and not wid.isdigit():
            return ""
        tpl = self.work_url_templates.get(kind) or self.work_url_templates.get("default") or ""
        if not isinstance(tpl, str) or not tpl:
            return ""
        handle = str(author_handle or "").strip()
        try:
            return tpl.format(work_id=wid, author_handle=handle, handle=handle)
        except (KeyError, ValueError, IndexError):
            return ""


DEFAULT_SOURCE_CAPABILITIES = SourceCapabilities()


@lru_cache(maxsize=64)
def load_manifest_capabilities(source: str) -> SourceCapabilities:
    """当 MediaDatabase 脱离 PluginManager 独立实例化时，按通用路径惰性读取 plugins/<source>/manifest.json。"""
    src = str(source or "").strip().lower()
    if not src or "/" in src or "\\" in src or ".." in src:
        return DEFAULT_SOURCE_CAPABILITIES
    mpath = os.path.join(_PLUGINS_DIR, src, "manifest.json")
    if not os.path.isfile(mpath):
        return DEFAULT_SOURCE_CAPABILITIES
    try:
        with open(mpath, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        return SourceCapabilities.from_manifest(manifest)
    except Exception:
        return DEFAULT_SOURCE_CAPABILITIES


VALID_WORK_KINDS = frozenset({"all", "works", "galleries"})


def normalize_work_kind(value: str | None) -> str:
    """归一化 work_kind 查询参数，空值或非法值统一回退为 'all'。"""
    kind = str(value or "").strip().lower()
    return kind if kind in VALID_WORK_KINDS else "all"


def matches_work_kind(
    source: str,
    work_kind: str | None,
    *,
    capabilities: SourceCapabilities | None = None,
) -> bool:
    """按 SourceCapabilities.work_as_folder 判定来源是否匹配 work_kind（零站点名硬编码）。"""
    kind = normalize_work_kind(work_kind)
    if kind == "all":
        return True
    caps = capabilities if capabilities is not None else load_manifest_capabilities(source)
    is_folder = bool(caps.work_as_folder)
    return is_folder if kind == "galleries" else (not is_folder)


def db_matches_work_kind(db: Any, source: str, work_kind: str | None) -> bool:
    """结合 DB 实例已注入能力（缺省回退 manifest）判定 DB 来源是否匹配 work_kind。"""
    kind = normalize_work_kind(work_kind)
    if kind == "all":
        return True
    get_caps = getattr(db, "get_capabilities", None)
    caps = get_caps(source) if callable(get_caps) else None
    return matches_work_kind(source, kind, capabilities=caps)


def filter_sources_by_work_kind(
    sources: list[str] | tuple[str, ...],
    work_kind: str | None,
) -> list[str]:
    """按 work_kind 过滤来源列表并保持原有顺序（零站点名硬编码）。"""
    kind = normalize_work_kind(work_kind)
    if kind == "all":
        return [norm for s in sources if (norm := str(s or "").strip().lower())]
    return [
        norm
        for s in sources
        if (norm := str(s or "").strip().lower()) and matches_work_kind(norm, kind)
    ]


def resolve_work_kind_sql_filter(
    conn: Any,
    work_kind: str | None,
    get_capabilities: Any = None,
    *,
    source: str | None = None,
    caps: SourceCapabilities | None = None,
) -> tuple[str | None, list[Any]]:
    """
    为单库或混合源查询解析 work_kind SQL 过滤条件（零站点名硬编码）：
    - 返回 (None, []) 表示无需附加过滤条件
    - 返回 ("1=0", []) 表示无匹配来源，调用方可直接返回空结果
    - 返回 (sql_clause, params) 表示需附加 LOWER(w.source) IN (...)
    """
    kind = normalize_work_kind(work_kind)
    if kind == "all":
        return None, []
    src = str(source or "").strip().lower()
    if src:
        eff_caps = caps if caps is not None else (get_capabilities(src) if callable(get_capabilities) else None)
        return (None, []) if matches_work_kind(src, kind, capabilities=eff_caps) else ("1=0", [])
    rows = conn.execute("SELECT DISTINCT LOWER(source) FROM creators WHERE source != ''").fetchall()
    sources = [str(r[0] or "").strip().lower() for r in rows if r and r[0]]
    if not sources:
        return "1=0", []
    allowed = [
        s
        for s in sources
        if matches_work_kind(s, kind, capabilities=get_capabilities(s) if callable(get_capabilities) else None)
    ]
    if len(allowed) == len(sources):
        return None, []
    if not allowed:
        return "1=0", []
    return f"LOWER(w.source) IN ({','.join('?' for _ in allowed)})", allowed
