# @role: 同文件夹图集元数据提取、标题规范化与高召回粗分桶器
"""同文件夹图集文本画像提取、标题去噪规范化与确定性高召回粗分桶器。

设计目标：
1. 从 `works` + `extra_metadata_json` + `tags_json` 提取紧凑纯文本画像（零站点硬编码）。
2. 两阶段确定性粗分桶：按共享作者/社团标签与归一化标题核心/2-gram 相似度建连通分量，
   孤立单本直接跳过（0 Token 消耗）。
3. 超过 `max_bucket_size`（默认 35）的超大桶按归一化标题前缀再切分为有序子桶，避免上下文膨胀。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import unicodedata
from typing import Any

DEFAULT_MAX_BUCKET_SIZE = 35
MAX_TITLE_LEN = 140
MAX_TAG_LEN = 32
MAX_AUTHORS = 4
MAX_GROUPS = 3
MAX_PARODIES = 3
MAX_CHARACTERS = 5
MAX_INTERNAL_CHAPTERS = 6
MAX_SERIES_SAMPLES = 4
MAX_EXISTING_SERIES_PER_BUCKET = 12

_BRACKET_BLOCK_RE = re.compile(
    r"\[[^\]]*\]|\([^)]*\)|【[^】]*】|（[^）]*）|\{[^}]*\}|《[^》]*》"
)
_EPISODE_SUFFIX_RE = re.compile(
    r"(?:"
    r"第\s*[0-9一二三四五六七八九十百千万〇零兩两]+[話话卷集回章部篇冊册]"
    r"|(?:ch(?:apter)?|ep(?:isode)?|part|vol(?:ume)?|act|stage|file|no\.?)\s*[.#:\-]?\s*\d+(?:\.\d+)?"
    r"|(?:前編|後編|中編|完結編|前篇|后篇|中篇|完结篇|續編|续编|續篇|续篇|番外編|番外篇|外伝|外传|総集編|总集篇)"
    r"|(?:[上中下前後前后]\s*[卷冊册篇部]?)"
    r"|(?:#\s*\d+(?:\.\d+)?)"
    r"|(?:\s*[-~～_]\s*\d+(?:\.\d+)?)"
    r"|(?:\s+\d+(?:\.\d+)?(?:\s*[-~～]\s*\d+)?)"
    r")\s*$",
    re.IGNORECASE,
)
_NON_CORE_CHAR_RE = re.compile(r"[^\w\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")
_GENERIC_CREATOR_NAMES: frozenset[str] = frozenset(
    {
        "various",
        "unknown",
        "n/a",
        "na",
        "none",
        "anthology",
        "anonymous",
        "佚名",
        "未知",
        "合集",
        "杂集",
        "無名",
        "无名",
    }
)


@dataclass(frozen=True)
class WorkTextProfile:
    """单本图集的紧凑纯文本元数据画像。"""

    work_id: int
    title: str
    raw_title: str = ""
    authors: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    parodies: tuple[str, ...] = ()
    characters: tuple[str, ...] = ()
    page_count: int = 0
    published_at: int = 0
    internal_chapters: tuple[str, ...] = ()
    normalized_core: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": self.work_id,
            "title": self.title,
        }
        if self.raw_title and self.raw_title != self.title:
            item["raw_title"] = self.raw_title
        if self.authors:
            item["authors"] = list(self.authors)
        if self.groups:
            item["groups"] = list(self.groups)
        if self.parodies:
            item["parodies"] = list(self.parodies)
        if self.characters:
            item["characters"] = list(self.characters)
        if self.page_count > 0:
            item["pages"] = self.page_count
        if self.published_at > 0:
            item["published_at"] = self.published_at
        if self.internal_chapters:
            item["chapters"] = list(self.internal_chapters)
        return item


@dataclass(frozen=True)
class ExistingSeriesSummary:
    """增量模式下注入候选桶的已有未锁定系列紧凑摘要。"""

    series_id: int
    title: str
    is_locked: bool
    work_ids: tuple[int, ...]
    member_samples: tuple[str, ...] = ()
    authors: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    normalized_core: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "series_id": self.series_id,
            "title": self.title,
            "work_ids": list(self.work_ids),
            "member_samples": list(self.member_samples),
        }


@dataclass(frozen=True)
class CandidateBucket:
    """单个待送入 LLM 的候选图集桶。"""

    bucket_index: int
    reason: str
    works: tuple[WorkTextProfile, ...]
    existing_series: tuple[ExistingSeriesSummary, ...] = ()


@dataclass(frozen=True)
class BucketingResult:
    """整文件夹确定性粗分桶结果。"""

    buckets: tuple[CandidateBucket, ...]
    skipped_isolated_work_ids: tuple[int, ...]
    total_candidate_works: int


def _nfkc_clean(text: Any, *, max_len: int = MAX_TITLE_LEN) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:max_len].strip()


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw or not isinstance(raw, str):
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _append_unique(dst: list[str], seen: set[str], value: Any, *, limit: int) -> None:
    if len(dst) >= limit:
        return
    clean = _nfkc_clean(value, max_len=MAX_TAG_LEN)
    if not clean:
        return
    key = clean.lower()
    if key in seen:
        return
    seen.add(key)
    dst.append(clean)


def _extract_str_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        parts = re.split(r"[,;/|、]+", raw)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                val = item.get("name") or item.get("tag") or item.get("title") or ""
                if val:
                    out.append(str(val))
            elif item is not None:
                s = str(item).strip()
                if s:
                    out.append(s)
        return out
    return []


def normalize_series_title_core(title: str) -> str:
    """剥离常见括号噪声与话次后缀，提取用于分桶匹配的归一化核心标题。"""
    s = _nfkc_clean(title, max_len=MAX_TITLE_LEN)
    if not s:
        return ""
    stripped = _BRACKET_BLOCK_RE.sub(" ", s).strip()
    candidate = stripped if stripped else s
    # 最多剥离 3 层尾部话次/卷次后缀（如 "foo 第2话 前篇"）
    for _ in range(3):
        updated = _EPISODE_SUFFIX_RE.sub("", candidate).strip()
        if not updated or updated == candidate:
            break
        candidate = updated
    core = _NON_CORE_CHAR_RE.sub("", candidate.lower())
    if not core:
        core = _NON_CORE_CHAR_RE.sub("", s.lower())
    return core[:64]


def _char_bigrams(core: str) -> frozenset[str]:
    if len(core) < 2:
        return frozenset()
    return frozenset(core[i : i + 2] for i in range(len(core) - 1))


def _core_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) >= 4 and len(b) >= 4 and (a.startswith(b[:4]) or b.startswith(a[:4])):
        # 公共前缀达到较短串的 60% 以上视为高相似
        shorter = min(len(a), len(b))
        lcp = 0
        for ca, cb in zip(a, b):
            if ca == cb:
                lcp += 1
            else:
                break
        if lcp >= 4 and lcp / shorter >= 0.55:
            return 0.85
    if len(a) < 3 or len(b) < 3:
        return 0.0
    ba = _char_bigrams(a)
    bb = _char_bigrams(b)
    if not ba or not bb:
        return 0.0
    inter = len(ba & bb)
    if inter == 0:
        return 0.0
    union = len(ba | bb)
    return inter / union if union > 0 else 0.0


def build_work_text_profile(row: dict[str, Any]) -> WorkTextProfile:
    """从单行 `works` 记录构造紧凑纯文本画像（零站点硬编码）。"""
    work_id = int(row["id"])
    title = _nfkc_clean(row.get("title"), max_len=MAX_TITLE_LEN) or f"Work #{work_id}"

    extra = _parse_json_safe(row.get("extra_metadata_json"), {})
    if not extra and isinstance(row.get("extra_metadata"), dict):
        extra = row["extra_metadata"]
    tags = _parse_json_safe(row.get("tags_json"), [])
    if not tags and isinstance(row.get("tags"), list):
        tags = row["tags"]

    raw_title = ""
    for k in ("title_jpn", "raw_title", "original_title", "jp_title"):
        val = _nfkc_clean(extra.get(k), max_len=MAX_TITLE_LEN)
        if val and val != title:
            raw_title = val
            break

    authors: list[str] = []
    seen_authors: set[str] = set()
    groups: list[str] = []
    seen_groups: set[str] = set()
    parodies: list[str] = []
    seen_parodies: set[str] = set()
    characters: list[str] = []
    seen_characters: set[str] = set()

    # 1. 从 tags_json 解析命名空间标签（如 artist:xxx / group:xxx / parody:xxx / character:xxx）
    for tag in tags:
        ns = ""
        name = ""
        if isinstance(tag, dict):
            ns = str(tag.get("namespace") or tag.get("ns") or "").strip().lower()
            name = str(tag.get("name") or tag.get("tag") or "").strip()
        elif isinstance(tag, str):
            text = tag.strip()
            if ":" in text:
                left, right = text.split(":", 1)
                ns = left.strip().lower()
                name = right.strip()
        if not name:
            continue
        if ns in ("artist", "author", "creator"):
            _append_unique(authors, seen_authors, name, limit=MAX_AUTHORS)
        elif ns in ("group", "circle"):
            _append_unique(groups, seen_groups, name, limit=MAX_GROUPS)
        elif ns in ("parody", "series"):
            _append_unique(parodies, seen_parodies, name, limit=MAX_PARODIES)
        elif ns in ("character", "char"):
            _append_unique(characters, seen_characters, name, limit=MAX_CHARACTERS)

    # 2. 从 extra_metadata 补充结构化字段
    for key in ("authors", "author", "artists", "artist"):
        for v in _extract_str_list(extra.get(key)):
            _append_unique(authors, seen_authors, v, limit=MAX_AUTHORS)
    for key in ("groups", "group", "circles", "circle"):
        for v in _extract_str_list(extra.get(key)):
            _append_unique(groups, seen_groups, v, limit=MAX_GROUPS)
    for key in ("parodies", "parody"):
        for v in _extract_str_list(extra.get(key)):
            _append_unique(parodies, seen_parodies, v, limit=MAX_PARODIES)
    for key in ("characters", "character"):
        for v in _extract_str_list(extra.get(key)):
            _append_unique(characters, seen_characters, v, limit=MAX_CHARACTERS)

    # 3. 若仍缺少作者，尝试回退到 works.author_name / author_handle
    if not authors:
        for fallback_key in ("author_name", "author_handle"):
            val = _nfkc_clean(row.get(fallback_key), max_len=MAX_TAG_LEN)
            if val and val.lower() not in _GENERIC_CREATOR_NAMES:
                _append_unique(authors, seen_authors, val, limit=MAX_AUTHORS)

    # 4. 内部已有章节名（如多子目录图集）
    internal_chapters: list[str] = []
    seen_ch: set[str] = set()
    raw_chapters = extra.get("chapters")
    if isinstance(raw_chapters, list):
        for ch in raw_chapters:
            if len(internal_chapters) >= MAX_INTERNAL_CHAPTERS:
                break
            if isinstance(ch, dict):
                ch_name = ch.get("title") or ch.get("dir_name") or ""
            else:
                ch_name = str(ch or "")
            _append_unique(internal_chapters, seen_ch, ch_name, limit=MAX_INTERNAL_CHAPTERS)

    page_count = int(row.get("media_count") or extra.get("filecount") or extra.get("page_count") or 0)
    published_at = int(row.get("published_at") or 0)
    core = normalize_series_title_core(title) or normalize_series_title_core(raw_title)

    return WorkTextProfile(
        work_id=work_id,
        title=title,
        raw_title=raw_title,
        authors=tuple(authors),
        groups=tuple(groups),
        parodies=tuple(parodies),
        characters=tuple(characters),
        page_count=max(0, page_count),
        published_at=max(0, published_at),
        internal_chapters=tuple(internal_chapters),
        normalized_core=core,
    )


def build_existing_series_summary(
    series_row: dict[str, Any],
    work_profiles_by_id: dict[int, WorkTextProfile],
) -> ExistingSeriesSummary:
    """基于系列摘要行与成员画像，构造用于增量分桶的 `ExistingSeriesSummary`。"""
    sid = int(series_row["id"])
    title = _nfkc_clean(series_row.get("title"), max_len=MAX_TITLE_LEN) or f"Series #{sid}"
    is_locked = bool(int(series_row.get("is_locked") or 0))
    work_ids = tuple(int(w) for w in (series_row.get("work_ids") or []) if int(w) > 0)

    members = list(series_row.get("members") or [])
    member_titles = [
        _nfkc_clean(m.get("title") or "", max_len=80)
        for m in members
        if isinstance(m, dict) and str(m.get("title") or "").strip()
    ]
    if len(member_titles) > MAX_SERIES_SAMPLES:
        samples = member_titles[:2] + member_titles[-2:]
    else:
        samples = member_titles

    authors: list[str] = []
    seen_a: set[str] = set()
    groups: list[str] = []
    seen_g: set[str] = set()
    for wid in work_ids:
        prof = work_profiles_by_id.get(wid)
        if not prof:
            continue
        for a in prof.authors:
            _append_unique(authors, seen_a, a, limit=MAX_AUTHORS)
        for g in prof.groups:
            _append_unique(groups, seen_g, g, limit=MAX_GROUPS)

    core = normalize_series_title_core(title)
    if not core and work_ids:
        first_prof = work_profiles_by_id.get(work_ids[0])
        if first_prof:
            core = first_prof.normalized_core

    return ExistingSeriesSummary(
        series_id=sid,
        title=title,
        is_locked=is_locked,
        work_ids=work_ids,
        member_samples=tuple(samples),
        authors=tuple(authors),
        groups=tuple(groups),
        normalized_core=core,
    )


class _DisjointSet:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _valid_creator_keys(authors: tuple[str, ...], groups: tuple[str, ...]) -> list[str]:
    keys: list[str] = []
    for a in authors:
        low = a.lower()
        if low and low not in _GENERIC_CREATOR_NAMES:
            keys.append(f"a:{low}")
    for g in groups:
        low = g.lower()
        if low and low not in _GENERIC_CREATOR_NAMES:
            keys.append(f"g:{low}")
    return keys


def _split_oversized_component(
    works: list[WorkTextProfile],
    existing: list[ExistingSeriesSummary],
    *,
    max_bucket_size: int,
) -> list[tuple[list[WorkTextProfile], list[ExistingSeriesSummary], str]]:
    """将超过 `max_bucket_size` 的巨桶按归一化标题前缀切分为有序子桶。"""
    sorted_works = sorted(
        works,
        key=lambda w: (w.normalized_core[:6], w.normalized_core, w.published_at, w.work_id),
    )
    # 先按 4 字前缀聚簇，再贪心装箱到 <= max_bucket_size
    prefix_groups: list[list[WorkTextProfile]] = []
    cur_prefix = None
    for w in sorted_works:
        pref = w.normalized_core[:4] if len(w.normalized_core) >= 4 else w.normalized_core
        if not prefix_groups or pref != cur_prefix:
            prefix_groups.append([w])
            cur_prefix = pref
        else:
            prefix_groups[-1].append(w)

    chunks: list[list[WorkTextProfile]] = []
    buf: list[WorkTextProfile] = []
    for grp in prefix_groups:
        if len(grp) > max_bucket_size:
            if buf:
                chunks.append(buf)
                buf = []
            for idx in range(0, len(grp), max_bucket_size):
                chunks.append(grp[idx : idx + max_bucket_size])
            continue
        if buf and len(buf) + len(grp) > max_bucket_size:
            chunks.append(buf)
            buf = list(grp)
        else:
            buf.extend(grp)
    if buf:
        chunks.append(buf)

    out: list[tuple[list[WorkTextProfile], list[ExistingSeriesSummary], str]] = []
    for sub_idx, chunk in enumerate(chunks, start=1):
        sub_existing: list[ExistingSeriesSummary] = []
        if existing:
            scored: list[tuple[float, ExistingSeriesSummary]] = []
            for es in existing:
                best = 0.0
                for w in chunk:
                    sim = _core_similarity(w.normalized_core, es.normalized_core)
                    if sim > best:
                        best = sim
                if best >= 0.35:
                    scored.append((best, es))
            if scored:
                scored.sort(key=lambda pair: (-pair[0], pair[1].series_id))
                sub_existing = [es for _, es in scored[:MAX_EXISTING_SERIES_PER_BUCKET]]
            elif len(existing) <= MAX_EXISTING_SERIES_PER_BUCKET:
                sub_existing = list(existing)
        out.append((chunk, sub_existing, f"split#{sub_idx}"))
    return out


def build_candidate_buckets(
    candidate_works: list[WorkTextProfile],
    existing_series: list[ExistingSeriesSummary] | None = None,
    *,
    max_bucket_size: int = DEFAULT_MAX_BUCKET_SIZE,
) -> BucketingResult:
    """对同文件夹待分配图集与未锁定已有系列执行确定性高召回粗分桶。"""
    cap = max(2, int(max_bucket_size or DEFAULT_MAX_BUCKET_SIZE))
    unlocked_series = [s for s in (existing_series or []) if not s.is_locked and len(s.work_ids) > 0]
    works = list(candidate_works)
    if not works:
        return BucketingResult(buckets=(), skipped_isolated_work_ids=(), total_candidate_works=0)

    n_works = len(works)
    total_nodes = n_works + len(unlocked_series)
    dsu = _DisjointSet(total_nodes)

    # 统一节点视图：0..n_works-1 为待分配图集，n_works..total_nodes-1 为未锁定已有系列
    node_cores: list[str] = [w.normalized_core for w in works] + [s.normalized_core for s in unlocked_series]
    node_creators: list[list[str]] = (
        [_valid_creator_keys(w.authors, w.groups) for w in works]
        + [_valid_creator_keys(s.authors, s.groups) for s in unlocked_series]
    )

    # 1. 共享作者/社团标签连边
    creator_index: dict[str, list[int]] = {}
    for idx, keys in enumerate(node_creators):
        for key in keys:
            creator_index.setdefault(key, []).append(idx)
    for nodes in creator_index.values():
        if len(nodes) >= 2:
            head = nodes[0]
            for other in nodes[1:]:
                dsu.union(head, other)

    # 2. 标题核心精确相等 / 前缀桶连边
    exact_core_index: dict[str, list[int]] = {}
    prefix_index: dict[str, list[int]] = {}
    bigram_index: dict[str, list[int]] = {}
    for idx, core in enumerate(node_cores):
        if len(core) >= 2:
            exact_core_index.setdefault(core, []).append(idx)
        if len(core) >= 4:
            prefix_index.setdefault(core[:4], []).append(idx)
        if len(core) >= 3:
            for bg in _char_bigrams(core):
                bigram_index.setdefault(bg, []).append(idx)

    for nodes in exact_core_index.values():
        if len(nodes) >= 2:
            head = nodes[0]
            for other in nodes[1:]:
                dsu.union(head, other)

    for nodes in prefix_index.values():
        if 2 <= len(nodes) <= 80:
            head = nodes[0]
            for other in nodes[1:]:
                dsu.union(head, other)

    # 3. 2-gram 倒排候选对相似度校验（跳过超高频通用 bigram 防 O(N^2)）
    pair_hits: dict[tuple[int, int], int] = {}
    for nodes in bigram_index.values():
        if len(nodes) < 2 or len(nodes) > 40:
            continue
        for i in range(len(nodes)):
            ni = nodes[i]
            for j in range(i + 1, len(nodes)):
                nj = nodes[j]
                if dsu.find(ni) == dsu.find(nj):
                    continue
                pair = (ni, nj) if ni < nj else (nj, ni)
                pair_hits[pair] = pair_hits.get(pair, 0) + 1

    for (ni, nj), shared in pair_hits.items():
        if shared < 2:
            continue
        if _core_similarity(node_cores[ni], node_cores[nj]) >= 0.45:
            dsu.union(ni, nj)

    # 聚合连通分量
    comp_works: dict[int, list[WorkTextProfile]] = {}
    comp_series: dict[int, list[ExistingSeriesSummary]] = {}
    for idx in range(n_works):
        root = dsu.find(idx)
        comp_works.setdefault(root, []).append(works[idx])
    for s_idx, es in enumerate(unlocked_series):
        root = dsu.find(n_works + s_idx)
        comp_series.setdefault(root, []).append(es)

    buckets: list[CandidateBucket] = []
    skipped_isolated: list[int] = []

    for root in sorted(comp_works.keys()):
        w_list = sorted(comp_works[root], key=lambda w: (w.published_at, w.title.lower(), w.work_id))
        s_list = sorted(comp_series.get(root, []), key=lambda s: s.series_id)

        # 孤立单本且无潜在可追加的已有系列 -> 0 Token 跳过
        if len(w_list) < 2 and not s_list:
            skipped_isolated.append(w_list[0].work_id)
            continue

        if len(w_list) <= cap:
            reason = _describe_bucket_reason(w_list, s_list)
            buckets.append(
                CandidateBucket(
                    bucket_index=len(buckets),
                    reason=reason,
                    works=tuple(w_list),
                    existing_series=tuple(s_list[:MAX_EXISTING_SERIES_PER_BUCKET]),
                )
            )
        else:
            for sub_w, sub_s, sub_tag in _split_oversized_component(w_list, s_list, max_bucket_size=cap):
                if len(sub_w) < 2 and not sub_s:
                    skipped_isolated.extend(w.work_id for w in sub_w)
                    continue
                reason = f"{_describe_bucket_reason(sub_w, sub_s)}({sub_tag})"
                buckets.append(
                    CandidateBucket(
                        bucket_index=len(buckets),
                        reason=reason,
                        works=tuple(sub_w),
                        existing_series=tuple(sub_s),
                    )
                )

    return BucketingResult(
        buckets=tuple(buckets),
        skipped_isolated_work_ids=tuple(skipped_isolated),
        total_candidate_works=n_works,
    )


def _describe_bucket_reason(
    works: list[WorkTextProfile],
    existing: list[ExistingSeriesSummary],
) -> str:
    for w in works:
        if w.authors:
            return f"author:{w.authors[0]}"
    for w in works:
        if w.groups:
            return f"group:{w.groups[0]}"
    for s in existing:
        if s.title:
            return f"series:{s.title[:24]}"
    if works and works[0].normalized_core:
        return f"title:{works[0].normalized_core[:16]}"
    return "cluster"
