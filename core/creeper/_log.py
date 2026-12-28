from datetime import datetime

from . import settings

DEBUG = 1
INFO = 2
WARNING = 3
ERROR = 4
FATAL = 5

_LEVEL_TO_NAME = {
    DEBUG: "DEBUG",
    INFO: "INFO",
    WARNING: "WARNING",
    ERROR: "ERROR",
    FATAL: "FATAL",
}

_NAME_TO_LEVEL = {
    "DEBUG": DEBUG,
    "INFO": INFO,
    "WARNING": WARNING,
    "ERROR": ERROR,
    "FATAL": FATAL,
}


def logLevelName(level: int) -> str:
    name = _LEVEL_TO_NAME.get(level)
    if name is None:
        raise ValueError(f"Unknown log level: {level}")
    return name


def logLevel(level: str) -> int:
    """
    返回日志等级,无法识别时默认 WARNING
    """
    if not isinstance(level, str):
        return WARNING
    return _NAME_TO_LEVEL.get(level.upper(), WARNING)


class Logger:
    @staticmethod
    def debug(component, timing, message):
        Logger._log(DEBUG, component=component, timing=timing, message=message)

    @staticmethod
    def info(component, timing, message):
        Logger._log(INFO, component=component, timing=timing, message=message)

    @staticmethod
    def warning(component, timing, message):
        Logger._log(WARNING, component=component, timing=timing, message=message)

    @staticmethod
    def error(component, timing, message):
        Logger._log(ERROR, component=component, timing=timing, message=message)

    @staticmethod
    def fatal(component, timing, message):
        Logger._log(FATAL, component=component, timing=timing, message=message)
        raise SystemExit(1)

    @staticmethod
    def _log(log_level: int, component: str, timing: str, message):
        if logLevel(settings.log_level) > log_level:
            return
        level_name = _LEVEL_TO_NAME[log_level]
        formatted = datetime.now().strftime("%H:%M:%S")
        print(f"{formatted} [{level_name}] {component}:Timing({timing})->{message}", flush=True)


logger = Logger
