# 所有域名最大并发量
concurrency = 32
# 针对每个域名的最大并发量
concurrency_per_host = 16
# 针对每个域名的两个请求之间的下载延迟(秒), 静态CDN资源建议为0
delay = 0.0
# 是否开启随机延迟,如开启,则会取delay的(0.5-1.5)倍随机时间
randomize_delay = True
# 针对每个请求的最大重试次数,0代表所有请求都不进行重试
retry_times = 3
# 重试退避基准时间(秒), 实际等待 retry_backoff * (2 ** attempt)
retry_backoff = 1.0
# 触发自动重试的HTTP状态码
retry_status_codes = [429, 500, 502, 503, 504]
# 针对所有请求的默认超时时间(秒)
connect_timeout = 10.0
read_timeout = 30.0
write_timeout = 10.0
pool_timeout = 30.0
# HTTP连接池配置
max_connections = 64
max_keepalive_connections = 32
# 可选代理地址(如 "http://127.0.0.1:7890"), None 表示不指定显式代理
proxy = None
# 当 proxy 为空时是否跟随系统/环境变量代理；False 表示强制直连
use_system_proxy = True
# 流式写入磁盘块大小(字节)
stream_chunk_size = 262144
# 默认请求头
default_headers = {
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
}

# 日志等级[DEBUG, INFO, WARNING, ERROR, FATAL]
log_level = "INFO"

import importlib.util
import json
import os
import sys
from typing import Any
import warnings


def _is_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def merge_values(original, new_value, key):
    """合并字典配置，其余类型以新值为准"""
    if isinstance(original, dict) and isinstance(new_value, dict):
        merged = original.copy()
        merged.update(new_value)
        return merged
    return new_value


def _apply_kv(current_globals: dict, key: str, new_value, source_name: str) -> None:
    if key in current_globals:
        old_value = current_globals[key]
        compatible = (
            old_value is None
            or new_value is None
            or type(old_value) is type(new_value)
            or (_is_number(old_value) and _is_number(new_value))
        )
        if not compatible:
            warnings.warn(
                f"配置项类型不一致: '{key}' (默认类型: {type(old_value).__name__}, "
                f"{source_name} 类型: {type(new_value).__name__}) —— 已使用新值。",
                UserWarning,
            )
            current_globals[key] = new_value
        else:
            current_globals[key] = merge_values(old_value, new_value, key)
    else:
        current_globals[key] = new_value


def apply_dict(dl_cfg: dict[str, Any], source_name: str = "dict") -> None:
    """直接将字典形式的 downloader 配置应用到全局 settings。"""
    if not isinstance(dl_cfg, dict):
        return
    current_globals = globals()
    for key, new_value in dl_cfg.items():
        if not str(key).startswith("_"):
            _apply_kv(current_globals, str(key), new_value, source_name)


def _find_json_config_path() -> str | None:
    """优先查找统一配置文件 config.json"""
    candidates = [
        os.path.join(os.getcwd(), "config.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json"),
    ]
    for candidate in candidates:
        abs_candidate = os.path.abspath(candidate)
        if os.path.isfile(abs_candidate):
            return abs_candidate
    return None


def _find_settings_path() -> str | None:
    """向后兼容：若无 config.json 则回退查找 settings.py"""
    candidates = [
        os.path.join(os.getcwd(), "settings.py"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.py"),
    ]
    self_path = os.path.abspath(__file__)
    for candidate in candidates:
        abs_candidate = os.path.abspath(candidate)
        if abs_candidate != self_path and os.path.isfile(abs_candidate):
            return abs_candidate
    return None


def load_settings(config_path: str | None = None):
    """
    优先从指定路径或项目统一的 config.json（downloader 段）加载下载器与日志配置；
    若不存在 config.json，则兼容回退读取 legacy settings.py。
    """
    current_globals = globals()

    json_path = os.path.abspath(config_path) if config_path else _find_json_config_path()
    if json_path is not None and os.path.isfile(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            dl_cfg = data.get("downloader") if isinstance(data, dict) else None
            if isinstance(dl_cfg, dict):
                apply_dict(dl_cfg, source_name=os.path.basename(json_path))
                return
        except Exception as e:
            print(f"加载 {json_path} 下载配置失败：{e}")

    settings_path = _find_settings_path()
    if settings_path is None:
        return

    spec = importlib.util.spec_from_file_location("loaded_settings", settings_path)
    if spec is None or spec.loader is None:
        return
    loaded_settings = importlib.util.module_from_spec(spec)
    sys.modules["loaded_settings"] = loaded_settings
    try:
        spec.loader.exec_module(loaded_settings)
    except Exception as e:
        print(f"加载 settings.py 失败：{e}")
        return

    for key in dir(loaded_settings):
        if key.startswith("__"):
            continue
        _apply_kv(current_globals, key, getattr(loaded_settings, key), "settings.py")


load_settings()
