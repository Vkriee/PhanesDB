import asyncio
import os
import subprocess


def print_key(dic, inc=0):
    """
    将一个字典的键以文件树的样式打印出来
    """
    for key in dic.keys():
        print(" " * inc + str(key))
        if isinstance(dic[key], dict):
            print_key(dic[key], inc + 2)


def find_task(task_name: str) -> bool:
    """
    查找名为 {task_name} 的进程是否存在
    """
    try:
        output = subprocess.check_output(["tasklist"], stderr=subprocess.DEVNULL)
        text = output.decode("gbk", errors="ignore")
        return f"{task_name}.exe".lower() in text.lower()
    except Exception as e:
        print(e)
        return False


def kill(task_name: str) -> None:
    """
    杀死名为 {task_name} 的进程
    """
    try:
        subprocess.run(
            ["taskkill", "/im", f"{task_name}.exe", "/f"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        pass


def makeIfNotExists(path: str) -> None:
    if path:
        os.makedirs(path, exist_ok=True)


def try_paths(obj, *paths):
    for path in paths:
        try:
            current = obj
            for key in path:
                current = current[key]
            return current
        except (KeyError, IndexError, TypeError):
            continue
    return None


class Task:
    """
    一个延迟执行的可等待对象，可以被 await 多次，
    并支持完成回调和异常回调链
    """

    def __init__(self, coro):
        self._coro = coro
        self._task = None
        self._event = asyncio.Event()
        self._result = None
        self._exception = None
        self._callbacks = []
        self._exception_callbacks = []

    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._runner())

    def add_done_callback(self, fn):
        if self._event.is_set() and self._exception is None:
            fn(self._result)
        else:
            self._callbacks.append(fn)

    def add_exception_callback(self, fn):
        if self._event.is_set() and self._exception is not None:
            fn(self._exception)
        else:
            self._exception_callbacks.append(fn)

    async def _runner(self):
        try:
            self._result = await self._coro
            self._event.set()
            for cb in self._callbacks:
                try:
                    cb(self._result)
                except Exception as ex:
                    print(ex)
        except Exception as e:
            self._exception = e
            self._event.set()
            for cb in self._exception_callbacks:
                try:
                    cb(e)
                except Exception as ex:
                    print(ex)

    def __await__(self):
        async def _wait():
            await self._event.wait()
            if self._exception is not None:
                raise self._exception
            return self._result

        return _wait().__await__()
