from asyncio import Task
from collections import deque
from typing import Callable, Coroutine

from ._log import logger
from ._models import Request


class BaseSpider:
    """
    1. engine 调用 init 方法初始化爬虫
    2. engine 通过 spider.done 判断爬虫是否完成
    3. engine 从待处理队列中轮询取出请求并调度下载
    """

    # 保存所有有未处理请求的爬虫（deque + set 实现 O(1) 轮转调度）
    _waitings: deque["BaseSpider"] = deque()
    _waiting_set: set["BaseSpider"] = set()
    _on_enqueue: list[Callable[[], None]] = []

    _name = "BaseSpider"

    def __init__(self):
        self._queue: deque[Request] = deque()
        self.task: Task | None = None

    def init(self) -> Coroutine | None:
        """
        子类可实现该方法
        完成爬虫初始化工作,该方法会在 engine.crawl 阶段执行
        可以是同步或异步函数
        返回值会作为协程被执行,且作为爬虫是否完成的判断条件之一
        """
        return None

    async def close(self):
        """
        子类可实现该方法,该方法会在爬虫结束后执行,可以是同步或异步函数
        """
        logger.info(self.name, "close", "已完成")

    def done(self) -> bool:
        """
        engine 调用该方法确认爬虫是否完成
        """
        return (self.task is None or self.task.done()) and len(self._queue) == 0

    def enqueue_request(self, request: Request, *, front: bool = False) -> None:
        if not isinstance(request, Request):
            raise TypeError(f"应该传入一个Request对象,实际传入了{request.__class__.__name__}")

        if front:
            self._queue.append(request)
        else:
            self._queue.appendleft(request)
        if self not in BaseSpider._waiting_set:
            BaseSpider._waiting_set.add(self)
            BaseSpider._waitings.append(self)

        for hook in list(BaseSpider._on_enqueue):
            try:
                hook()
            except Exception:
                pass

    @staticmethod
    def dequeue_request() -> tuple["BaseSpider | None", "Request | None"]:
        while BaseSpider._waitings:
            spider = BaseSpider._waitings.popleft()
            if not spider._queue:
                BaseSpider._waiting_set.discard(spider)
                continue
            request = spider._queue.pop()
            if spider._queue:
                # 轮转放回队尾，多爬虫并发时公平调度
                BaseSpider._waitings.append(spider)
            else:
                BaseSpider._waiting_set.discard(spider)
            return spider, request
        return None, None

    @staticmethod
    def pending() -> bool:
        return len(BaseSpider._waitings) > 0

    @classmethod
    def clear_waitings(cls) -> None:
        cls._waitings.clear()
        cls._waiting_set.clear()

    def __hash__(self):
        return id(self)

    def __eq__(self, value):
        return self is value

    def __len__(self):
        return len(self._queue)

    @classmethod
    def len(cls) -> int:
        return sum(len(spider) for spider in cls._waitings)

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, name: str):
        self._name = f"{self.__class__.__name__}<{name}>"
