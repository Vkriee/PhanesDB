import signal
import threading
from typing import Callable

from ._log import logger

_callbacks: list[Callable] = []
_bound = False
_exiting = False


def is_exiting() -> bool:
    return _exiting


def reset_exit_state() -> None:
    """重置退出状态（主要用于测试场景）"""
    global _exiting
    _exiting = False


def register_on_exit(callback: Callable) -> None:
    global _bound
    if callback not in _callbacks:
        _callbacks.append(callback)
    if not _bound and threading.current_thread() is threading.main_thread():
        try:
            signal.signal(signal.SIGINT, _on_exit)
            signal.signal(signal.SIGTERM, _on_exit)
            _bound = True
        except (ValueError, OSError):
            pass


def unregister_on_exit(callback: Callable) -> None:
    try:
        _callbacks.remove(callback)
    except ValueError:
        pass


def _on_exit(signum, frame):
    global _exiting
    if _exiting:
        logger.warning("exiter", "on_exit", "再次收到退出信号，强制中断程序")
        raise KeyboardInterrupt
    _exiting = True
    logger.info("exiter", "on_exit", "收到退出信号，正在安全关闭，请稍候(再次按 Ctrl+C 强制退出)...")
    for callback in list(_callbacks):
        try:
            name = getattr(callback, "__qualname__", repr(callback))
            logger.debug("exiter", "on_exit", f"正在执行<{name}>...")
            callback()
        except Exception as ex:
            name = getattr(callback, "__qualname__", repr(callback))
            logger.error(
                "exiter",
                "on_exit",
                f"在执行<{name}>函数时发生错误:<{ex.__class__.__name__}:{ex}>",
            )
