"""
@role: 搜索表达式词法分词、递归下降布尔 AST 解析与站点三值逻辑剪枝
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from typing import Any

VALID_RATING_LEVELS: tuple[str, ...] = ("all_ages", "r15", "r18", "r18g", "unrated")
_VALID_RATING_LEVEL_SET: frozenset[str] = frozenset(VALID_RATING_LEVELS)

_MAX_QUERY_CHARS = 4096
_MAX_TOKENS = 256
_MAX_PAREN_DEPTH = 16

_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")

_MEDIA_TYPE_ALIASES: dict[str, str] = {
    "video": "video",
    "image": "image",
    "photo": "image",
    "gif": "gif",
    "live_images": "live_images",
    "live": "live_images",
    "text": "text",
}


class _ParseError(ValueError):
    """内部解析异常，统一转为 errors 字段而不降级为自由词。"""


def _parse_date_bounds(spec: str) -> tuple[int, int]:
    """将 YYYY / YYYY-MM / YYYY-MM-DD 严格转为本地时区半开区间 [start_ts, end_ts)。"""
    raw = (spec or "").strip()
    m = _DATE_RE.match(raw)
    if not m:
        raise _ParseError(f"invalid_date:{raw}")
    year = int(m.group(1))
    if year < 1970 or year > 2100:
        raise _ParseError(f"invalid_date:{raw}")
    month_s, day_s = m.group(2), m.group(3)
    try:
        if month_s is None:
            start_dt = dt.datetime(year, 1, 1, 0, 0, 0)
            end_dt = dt.datetime(year + 1, 1, 1, 0, 0, 0)
        elif day_s is None:
            month = int(month_s)
            last_day = calendar.monthrange(year, month)[1]
            start_dt = dt.datetime(year, month, 1, 0, 0, 0)
            end_dt = dt.datetime(year, month, last_day, 0, 0, 0) + dt.timedelta(days=1)
        else:
            month = int(month_s)
            day = int(day_s)
            start_dt = dt.datetime(year, month, day, 0, 0, 0)
            end_dt = start_dt + dt.timedelta(days=1)
    except ValueError as exc:
        raise _ParseError(f"invalid_date:{raw}") from exc

    return int(start_dt.timestamp()), int(end_dt.timestamp())


def _parse_date_atom(prefix: str, spec: str) -> dict[str, Any]:
    val = (spec or "").strip()
    if not val:
        raise _ParseError(f"empty_date:{prefix}")

    gte: int | None = None
    lt: int | None = None

    if prefix == "after":
        gte, _ = _parse_date_bounds(val)
    elif prefix == "before":
        lt, _ = _parse_date_bounds(val)
    else:
        # date: 支持 A..B / >= / > / <= / < / 精确日/月/年
        if ".." in val:
            parts = val.split("..")
            if len(parts) != 2:
                raise _ParseError(f"invalid_date_range:{val}")
            left, right = parts[0].strip(), parts[1].strip()
            if not left and not right:
                raise _ParseError(f"invalid_date_range:{val}")
            if left:
                gte, _ = _parse_date_bounds(left)
            if right:
                _, lt = _parse_date_bounds(right)
            if gte is not None and lt is not None and gte >= lt:
                raise _ParseError(f"invalid_date_range:{val}")
        elif val.startswith(">="):
            gte, _ = _parse_date_bounds(val[2:])
        elif val.startswith(">"):
            _, gte = _parse_date_bounds(val[1:])
        elif val.startswith("<="):
            _, lt = _parse_date_bounds(val[2:])
        elif val.startswith("<"):
            lt, _ = _parse_date_bounds(val[1:])
        else:
            gte, lt = _parse_date_bounds(val)

    return {
        "op": "atom",
        "kind": "date",
        "gte": gte,
        "lt": lt,
        "raw": f"{prefix}:{val}",
    }


def _classify_term(raw: str, *, fully_quoted: bool) -> dict[str, Any]:
    """将单个词元分类为 AST 原子节点；结构化前缀严格校验，非法值直接抛 _ParseError。"""
    clean = raw.strip()
    if not clean:
        raise _ParseError("empty_term")

    # 兼容 "#带空格标签" 与 "@带空格作者" 写法
    if clean.startswith("#"):
        val = clean[1:].strip()
        if not val:
            raise _ParseError("empty_tag")
        return {"op": "atom", "kind": "tag", "value": val}

    if clean.startswith("@"):
        val = clean[1:].strip()
        if not val:
            raise _ParseError("empty_author")
        return {"op": "atom", "kind": "author", "value": val}

    # 纯引号包裹的非 #/@ 短语一律视为字面自由词（如 "or"、"type:foo"）
    if fully_quoted:
        return {"op": "atom", "kind": "text", "value": clean}

    if ":" in clean:
        head, tail = clean.split(":", 1)
        head_low = head.strip().lower()
        tail_clean = tail.strip()
        tail_low = tail_clean.lower()

        if head_low in ("source", "site"):
            if not tail_low:
                raise _ParseError("empty_source")
            return {"op": "atom", "kind": "source", "value": tail_low}

        if head_low in ("type", "media"):
            mapped = _MEDIA_TYPE_ALIASES.get(tail_low)
            if not mapped:
                raise _ParseError(f"invalid_media_type:{tail_clean}")
            return {"op": "atom", "kind": "media_type", "value": mapped}

        if head_low == "is":
            if tail_low in ("fav", "favorite", "liked"):
                return {"op": "atom", "kind": "is_fav", "value": True}
            mapped = _MEDIA_TYPE_ALIASES.get(tail_low)
            if mapped:
                return {"op": "atom", "kind": "media_type", "value": mapped}
            raise _ParseError(f"invalid_is_filter:{tail_clean}")

        if head_low == "rating":
            if tail_low not in _VALID_RATING_LEVEL_SET:
                raise _ParseError(f"invalid_rating:{tail_clean}")
            return {"op": "atom", "kind": "rating", "value": tail_low}

        if head_low == "has":
            if tail_low in ("face", "faces"):
                return {"op": "atom", "kind": "has_face", "value": True}
            raise _ParseError(f"invalid_has_filter:{tail_clean}")

        if head_low in ("date", "after", "before"):
            return _parse_date_atom(head_low, tail_clean)

    return {"op": "atom", "kind": "text", "value": clean}


def _tokenize(text: str) -> list[tuple[str, str, bool]]:
    """
    词法扫描，返回 (tok_type, value, fully_quoted) 列表。
    tok_type: LPAREN | RPAREN | AND | OR | NOT | MINUS | TERM
    """
    if len(text) > _MAX_QUERY_CHARS:
        raise _ParseError("query_too_long")

    tokens: list[tuple[str, str, bool]] = []
    n = len(text)
    i = 0

    def _read_quoted(start_idx: int) -> tuple[str, int]:
        # start_idx 指向开引号 '"'
        j = start_idx + 1
        buf: list[str] = []
        while j < n:
            ch = text[j]
            if ch == "\\" and j + 1 < n and text[j + 1] in ('"', "\\"):
                buf.append(text[j + 1])
                j += 2
                continue
            if ch == '"':
                return "".join(buf), j + 1
            buf.append(ch)
            j += 1
        raise _ParseError("unclosed_quote")

    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if len(tokens) >= _MAX_TOKENS:
            raise _ParseError("too_many_tokens")
        if ch == "(":
            tokens.append(("LPAREN", "(", False))
            i += 1
            continue
        if ch == ")":
            tokens.append(("RPAREN", ")", False))
            i += 1
            continue
        if ch == "-":
            # 前缀否定符：后面不能是空白、结尾或 ')'
            if i + 1 >= n or text[i + 1].isspace() or text[i + 1] == ")":
                raise _ParseError("dangling_minus")
            tokens.append(("MINUS", "-", False))
            i += 1
            continue
        if ch == '"':
            val, next_i = _read_quoted(i)
            if not val.strip():
                raise _ParseError("empty_quote")
            tokens.append(("TERM", val, True))
            i = next_i
            continue

        # 读取普通词元，支持前缀紧贴引号（如 #"long hair"、source:"pixiv"）
        buf: list[str] = []
        has_quote = False
        while i < n and not text[i].isspace() and text[i] not in ("(", ")"):
            if text[i] == '"':
                qval, next_i = _read_quoted(i)
                buf.append(qval)
                has_quote = True
                i = next_i
            else:
                buf.append(text[i])
                i += 1
        word = "".join(buf)
        upper = word.upper()
        if not has_quote and upper == "AND":
            tokens.append(("AND", word, False))
        elif not has_quote and upper == "OR":
            tokens.append(("OR", word, False))
        elif not has_quote and upper == "NOT":
            tokens.append(("NOT", word, False))
        else:
            tokens.append(("TERM", word, False))

    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, str, bool]]) -> None:
        self._tokens = tokens
        self._pos = 0
        self._depth = 0

    def _peek(self) -> tuple[str, str, bool] | None:
        if self._pos < len(self._tokens):
            return self._tokens[self._pos]
        return None

    def _consume(self) -> tuple[str, str, bool]:
        tok = self._tokens[self._pos]
        self._pos += 1
        return tok

    def parse(self) -> dict[str, Any]:
        node = self._parse_or()
        if self._peek() is not None:
            raise _ParseError(f"unexpected_token:{self._peek()[1]}")
        return node

    def _parse_or(self) -> dict[str, Any]:
        children = [self._parse_and()]
        while True:
            tok = self._peek()
            if tok is not None and tok[0] == "OR":
                self._consume()
                children.append(self._parse_and())
            else:
                break
        if len(children) == 1:
            return children[0]
        return {"op": "or", "children": children}

    def _parse_and(self) -> dict[str, Any]:
        children = [self._parse_not()]
        while True:
            tok = self._peek()
            if tok is None or tok[0] in ("RPAREN", "OR"):
                break
            if tok[0] == "AND":
                self._consume()
                nxt = self._peek()
                if nxt is None or nxt[0] in ("RPAREN", "OR", "AND"):
                    raise _ParseError("dangling_and")
                children.append(self._parse_not())
            else:
                # 空格隐式 AND
                children.append(self._parse_not())
        if len(children) == 1:
            return children[0]
        return {"op": "and", "children": children}

    def _parse_not(self) -> dict[str, Any]:
        tok = self._peek()
        if tok is not None and tok[0] in ("NOT", "MINUS"):
            self._consume()
            nxt = self._peek()
            if nxt is None or nxt[0] in ("RPAREN", "OR", "AND"):
                raise _ParseError("dangling_not")
            return {"op": "not", "child": self._parse_not()}
        return self._parse_primary()

    def _parse_primary(self) -> dict[str, Any]:
        tok = self._peek()
        if tok is None:
            raise _ParseError("unexpected_eof")
        if tok[0] == "LPAREN":
            self._consume()
            self._depth += 1
            if self._depth > _MAX_PAREN_DEPTH:
                raise _ParseError("max_depth_exceeded")
            if self._peek() is not None and self._peek()[0] == "RPAREN":
                raise _ParseError("empty_group")
            node = self._parse_or()
            close_tok = self._peek()
            if close_tok is None or close_tok[0] != "RPAREN":
                raise _ParseError("unclosed_paren")
            self._consume()
            self._depth -= 1
            return node
        if tok[0] == "TERM":
            _, val, fully_quoted = self._consume()
            return _classify_term(val, fully_quoted=fully_quoted)
        raise _ParseError(f"unexpected_token:{tok[1]}")


def _collect_summary(
    node: dict[str, Any] | None,
    *,
    negated: bool = False,
    in_or: bool = False,
    out: dict[str, Any],
) -> None:
    """提取向后兼容摘要字段（tags/authors/media_type/is_fav/rating_level/has_faces/sources/date_filters/or_groups）。"""
    if not node:
        return
    op = node.get("op")
    if op == "not":
        out["has_negation"] = True
        _collect_summary(node.get("child"), negated=not negated, in_or=in_or, out=out)
        return
    if op == "and":
        for ch in node.get("children") or []:
            _collect_summary(ch, negated=negated, in_or=in_or, out=out)
        return
    if op == "or":
        for ch in node.get("children") or []:
            _collect_summary(ch, negated=negated, in_or=True, out=out)
        return
    if op != "atom":
        return

    kind = node.get("kind")
    if negated:
        return
    if kind == "tag":
        out["tags"].append(node["value"])
    elif kind == "author":
        out["authors"].append(node["value"])
    elif kind == "source":
        if node["value"] not in out["sources"]:
            out["sources"].append(node["value"])
    elif kind == "date":
        out["date_filters"].append(node["raw"])
    elif not in_or:
        if kind == "media_type":
            out["media_type"] = node["value"]
        elif kind == "is_fav":
            out["is_fav"] = True
        elif kind == "rating":
            out["rating_level"] = node["value"]
        elif kind == "has_face":
            out["has_faces"] = True


def _extract_legacy_or_groups(node: dict[str, Any] | None) -> list[list[str]]:
    """
    仅为向后兼容保留的自由词 or_groups 摘要视图（仅当表达式由纯正自由词 AND/OR 组成时提取）。
    实际查询执行已完全由 AST 驱动。
    """
    if not node:
        return []
    op = node.get("op")
    if op == "atom":
        if node.get("kind") == "text":
            return [[node["value"]]]
        return []
    if op == "or":
        groups: list[list[str]] = []
        for ch in node.get("children") or []:
            groups.extend(_extract_legacy_or_groups(ch))
        return groups
    if op == "and":
        flat: list[str] = []
        for ch in node.get("children") or []:
            if ch.get("op") == "atom" and ch.get("kind") == "text":
                flat.append(ch["value"])
        return [flat] if flat else []
    return []


def parse_search_query(raw_query: str) -> dict[str, Any]:
    """
    解析顶栏复合搜索表达式为布尔 AST 与向后兼容摘要字典。
    严格模式：语法错误、未闭合引号/括号、非法日期或枚举值均记录在 errors 中且 ast=None，
    绝不降级为自由文本搜索。
    """
    text = (raw_query or "").strip()
    base: dict[str, Any] = {
        "raw": text,
        "tags": [],
        "authors": [],
        "sources": [],
        "date_filters": [],
        "media_type": None,
        "is_fav": False,
        "rating_level": None,
        "has_faces": False,
        "has_negation": False,
        "or_groups": [],
        "ast": None,
        "errors": [],
    }
    if not text:
        return base

    try:
        tokens = _tokenize(text)
        if not tokens:
            return base
        ast = _Parser(tokens).parse()
    except _ParseError as exc:
        base["errors"] = [str(exc)]
        return base

    base["ast"] = ast
    _collect_summary(ast, out=base)
    base["or_groups"] = _extract_legacy_or_groups(ast)
    return base


def _eval_source_tristate(node: dict[str, Any] | None, site_low: str) -> bool | None:
    if not node:
        return True
    op = node.get("op")
    if op == "atom":
        if node.get("kind") == "source":
            return str(node.get("value") or "").lower() == site_low
        return None
    if op == "not":
        v = _eval_source_tristate(node.get("child"), site_low)
        return None if v is None else (not v)
    if op == "and":
        vals = [_eval_source_tristate(ch, site_low) for ch in (node.get("children") or [])]
        if any(v is False for v in vals):
            return False
        if all(v is True for v in vals):
            return True
        return None
    if op == "or":
        vals = [_eval_source_tristate(ch, site_low) for ch in (node.get("children") or [])]
        if any(v is True for v in vals):
            return True
        if all(v is False for v in vals):
            return False
        return None
    return None


def can_match_source(parsed_query: dict[str, Any], site: str) -> bool:
    """
    三值逻辑判定某站点分库是否可能命中该搜索表达式。
    - 表达式有语法错误：返回 False（直接短路为空）
    - 表达式为空：返回 True
    - 仅当静态判定必然为 False 时返回 False（安全剪枝，绝不漏判）
    """
    if parsed_query.get("errors"):
        return False
    ast = parsed_query.get("ast")
    if not ast:
        return True
    site_low = (site or "").strip().lower()
    if not site_low:
        return True
    return _eval_source_tristate(ast, site_low) is not False
