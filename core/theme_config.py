"""全局主题配置读写、校验、原子持久化、故障恢复与默认预设模块。"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from typing import Any

from .app_config import DATA_DIR

THEME_SCHEMA_VERSION = 1
THEME_CONFIG_DIR = os.path.join(DATA_DIR, "config")
THEME_CONFIG_PATH = os.path.join(THEME_CONFIG_DIR, "theme.json")
DEFAULT_PRESET_ID = "dark"

BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "dark": {
        "seed": {"accent": "#f07197", "neutral": "#0e0e11", "mode": "dark"},
        "appBgOpacity": 1.0,
        "overrides": {},
    },
    "light": {
        "seed": {"accent": "#db2777", "neutral": "#f4f5f7", "mode": "light"},
        "appBgOpacity": 1.0,
        "overrides": {},
    },
    "system": {
        "seed": {"accent": "#f07197", "neutral": "#0e0e11", "mode": "dark"},
        "appBgOpacity": 1.0,
        "overrides": {},
    },
}

_HEX6_RE = re.compile(r"^#([0-9a-fA-F]{6})$")
_HEX_ANY_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_TOKEN_NAME_RE = re.compile(r"^--[a-z][a-z0-9-]{1,62}$")
_CSS_FUNC_RE = re.compile(
    r"^(?:rgb|rgba|hsl|hsla|hwb|lab|lch|oklab|oklch|color|color-mix|var)\(.+\)$",
    re.IGNORECASE,
)
_SAFE_KEYWORDS = frozenset({"transparent", "currentcolor", "inherit"})
_FORBIDDEN_SNIPPETS = (";", "{", "}", "<", ">", "\n", "\r", "/*", "*/", "url(", "expression(", "@import", "javascript:")

_LOCK = threading.RLock()
_SYNC_VERSION = 0


def _balanced_parens(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def normalize_hex6(value: Any, fallback: str) -> str:
    if isinstance(value, str):
        m = _HEX6_RE.match(value.strip())
        if m:
            return f"#{m.group(1).lower()}"
    return fallback.lower()


def is_valid_css_token_value(token_name: str, value: Any) -> bool:
    """校验单个覆盖值是否为安全的 CSS 颜色/阴影表达式（防止非法或注入值写入）。"""
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s or len(s) > 240:
        return False
    low = s.lower()
    for bad in _FORBIDDEN_SNIPPETS:
        if bad in low:
            return False
    if not _balanced_parens(s):
        return False
    if token_name.startswith("--shadow-"):
        if low == "none":
            return True
        # 阴影值需至少包含长度单位或颜色函数/hex/var
        return bool(
            re.search(r"\b\d+(?:\.\d+)?px\b", low)
            or _HEX_ANY_RE.search(s)
            or re.search(r"\b(?:rgb|rgba|hsl|hsla|color-mix|var)\(", low)
        )
    if low in _SAFE_KEYWORDS:
        return True
    if _HEX_ANY_RE.match(s):
        return True
    if _CSS_FUNC_RE.match(s):
        if low.startswith("var("):
            inner = s[4:-1].strip()
            return bool(_TOKEN_NAME_RE.match(inner))
        return True
    return False


def create_default_theme_config(preset_id: str = DEFAULT_PRESET_ID) -> dict[str, Any]:
    """根据预设生成标准主题配置对象（仅含种子与空覆盖层）。"""
    pid = preset_id if preset_id in BUILTIN_PRESETS else DEFAULT_PRESET_ID
    preset = BUILTIN_PRESETS[pid]
    return {
        "version": THEME_SCHEMA_VERSION,
        "preset": pid,
        "seed": copy.deepcopy(preset["seed"]),
        "overrides": {},
        "appBgOpacity": float(preset["appBgOpacity"]),
    }


def _is_supported_version(raw_version: Any) -> bool:
    if raw_version is None:
        return True
    if isinstance(raw_version, bool):
        return False
    if isinstance(raw_version, int):
        return 1 <= raw_version <= THEME_SCHEMA_VERSION
    return False


def normalize_theme_config(raw: Any) -> dict[str, Any]:
    """规范化主题配置：版本不识别时回退默认，非法色值逐项丢弃回退。"""
    if not isinstance(raw, dict):
        return create_default_theme_config()

    if not _is_supported_version(raw.get("version")):
        return create_default_theme_config()

    # 已废弃的旧预设 ID 直接干净切换到新版 dark 体系，不沿用旧色板或覆盖层
    preset_raw = raw.get("preset")
    if not isinstance(preset_raw, str) or preset_raw not in BUILTIN_PRESETS:
        return create_default_theme_config(DEFAULT_PRESET_ID)
    preset_id = preset_raw
    preset = BUILTIN_PRESETS[preset_id]
    preset_seed = preset["seed"]

    raw_seed = raw.get("seed") if isinstance(raw.get("seed"), dict) else {}
    mode_raw = raw_seed.get("mode")
    mode = mode_raw if mode_raw in ("dark", "light") else preset_seed["mode"]
    seed = {
        "accent": normalize_hex6(raw_seed.get("accent"), preset_seed["accent"]),
        "neutral": normalize_hex6(raw_seed.get("neutral"), preset_seed["neutral"]),
        "mode": mode,
    }

    raw_overrides = raw.get("overrides")
    overrides: dict[str, str] = {}
    if isinstance(raw_overrides, dict):
        for k, v in raw_overrides.items():
            if isinstance(k, str) and _TOKEN_NAME_RE.match(k) and is_valid_css_token_value(k, v):
                overrides[k] = v.strip()

    raw_op = raw.get("appBgOpacity")
    try:
        if isinstance(raw_op, bool) or raw_op is None:
            raise ValueError("invalid opacity")
        op = float(raw_op)
        if op != op:  # NaN
            raise ValueError("nan")
        op = round(max(0.0, min(1.0, op)), 2)
    except (TypeError, ValueError):
        op = float(preset["appBgOpacity"])

    return {
        "version": THEME_SCHEMA_VERSION,
        "preset": preset_id,
        "seed": seed,
        "overrides": overrides,
        "appBgOpacity": op,
    }


def _try_read_valid_theme_file(file_path: str) -> dict[str, Any] | None:
    if not os.path.isfile(file_path):
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    if not _is_supported_version(raw.get("version")):
        return None
    return normalize_theme_config(raw)


def load_theme_config(path: str | None = None) -> dict[str, Any]:
    """读取 theme.json；主文件损坏或版本高于当前时依次尝试 .bak 恢复并最终回退默认。"""
    target = path or THEME_CONFIG_PATH
    with _LOCK:
        cfg = _try_read_valid_theme_file(target)
        if cfg is not None:
            return cfg
        bak_cfg = _try_read_valid_theme_file(f"{target}.bak")
        if bak_cfg is not None:
            return bak_cfg
        return create_default_theme_config()


def _write_bytes_atomic(dest_path: str, payload: bytes) -> None:
    tmp_path = f"{dest_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_theme_config(data: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    """原子落盘 theme.json（先备份旧有效版本至 .bak，再写 .tmp 并 os.replace）。"""
    global _SYNC_VERSION
    target = path or THEME_CONFIG_PATH
    normalized = normalize_theme_config(data)
    serialized = (json.dumps(normalized, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    with _LOCK:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)

        # 仅当现有主文件合法时更新 .bak，避免损坏内容污染上一份好备份
        if _try_read_valid_theme_file(target) is not None:
            try:
                with open(target, "rb") as rf:
                    prev_bytes = rf.read()
                _write_bytes_atomic(f"{target}.bak", prev_bytes)
            except OSError:
                pass

        _write_bytes_atomic(target, serialized)
        _SYNC_VERSION += 1
        return copy.deepcopy(normalized)


def reset_theme_config(path: str | None = None) -> dict[str, Any]:
    """将主题配置恢复为默认预设并原子落盘。"""
    return save_theme_config(create_default_theme_config(), path=path)


def get_theme_sync_version() -> int:
    """获取单调递增的主题同步版本号（供 WS theme_changed 去乱序使用）。"""
    with _LOCK:
        return _SYNC_VERSION


def theme_from_legacy_preferences(prefs: dict[str, Any] | None) -> dict[str, Any]:
    """将旧版 app_settings.json.preferences 中的主题项映射为新版 theme.json 结构。"""
    if not isinstance(prefs, dict):
        return create_default_theme_config()

    legacy_theme = str(prefs.get("theme") or "dark").strip().lower()
    if legacy_theme == "light":
        preset_id = "light"
    elif legacy_theme == "system":
        preset_id = "system"
    else:
        preset_id = DEFAULT_PRESET_ID
    cfg = create_default_theme_config(preset_id)

    accent = prefs.get("accent_color")
    if preset_id in ("dark", "light", "system") and legacy_theme in ("dark", "light", "system"):
        if isinstance(accent, str) and _HEX6_RE.match(accent.strip()):
            cfg["seed"]["accent"] = accent.strip().lower()

    return normalize_theme_config(cfg)
