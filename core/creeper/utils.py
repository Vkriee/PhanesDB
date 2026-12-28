import inspect


async def call(func, *args, **kwargs):
    """
    统一调用同步或异步函数。
    """
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


class Counter:
    """
    with <Counter>:
        xxxx
    len(<Counter>)
    """

    def __init__(self):
        self.count = 0

    def __enter__(self):
        self.count += 1
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.count -= 1

    def __len__(self) -> int:
        return self.count
