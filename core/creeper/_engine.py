import asyncio
import traceback
from typing import Coroutine, Iterable

from . import settings
from ._downloader import Downloader
from ._exit import register_on_exit, unregister_on_exit
from ._log import logger
from ._models import Request, Response
from ._spider import BaseSpider
from .utils import Counter, call


class Engine:
    """
    事件驱动异步调度引擎：
    - 严格受控的并发任务数（避免协程爆炸）
    - 零轮询延迟（基于 asyncio.Event 立即派发请求）
    - 异常安全 & 优雅退出（安全取消任务、等待回调结束并关闭连接池）
    """

    def __init__(self, downloader: Downloader | None = None):
        # 保存所有正在运行的爬虫
        self._queue: list[BaseSpider] = []
        # 保存正在初始化中的爬虫
        self._init_queue: list[BaseSpider] = []
        # 退出标记
        self._closed: bool = False
        # 记录所有正在进行的解析/回调数量
        self._parsings = Counter()
        # 保存所有正在进行中的请求
        self._downloading: dict[BaseSpider, set[Request]] = {}
        # 强引用所有下载与初始化协程，避免 GC 提前回收并支持优雅关闭
        self._download_tasks: set[asyncio.Task] = set()
        self._crawl_tasks: set[asyncio.Task] = set()
        self._pending_spiders: int = 0
        # 正在执行中的下载数（同步增减，防止同一 tick 创建海量协程）
        self._in_flight: int = 0
        self._wakeup: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self.downloader = downloader if downloader is not None else Downloader()

        def _on_stop():
            self.stop()

        self._stop_callback = _on_stop
        register_on_exit(self._stop_callback)

    def stop(self) -> None:
        self._closed = True
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._notify)
            except RuntimeError:
                pass
        else:
            self._notify()

    def _notify(self) -> None:
        if self._wakeup is not None:
            self._wakeup.set()

    def _can_dispatch(self) -> bool:
        return (
            not self._closed
            and self._in_flight < settings.concurrency
            and BaseSpider.pending()
        )

    async def crawl(self, spider: BaseSpider):
        if not isinstance(spider, BaseSpider):
            logger.error("Engine", "crawl", f"<TypeError: 期望 BaseSpider, 实际传入 {type(spider).__name__}>")
            return
        if self._closed:
            logger.info("Engine", "crawl", f"主循环已关闭,停止初始化<{spider.name}>")
            return

        logger.info("Engine", "crawl", f"{spider.name} 初始化中...")
        self._init_queue.append(spider)
        self._notify()
        try:
            coro = await call(spider.init)
            if self._closed:
                if isinstance(coro, Coroutine):
                    coro.close()
                return
            if isinstance(coro, Coroutine):
                spider.task = asyncio.create_task(coro)
                spider.task.add_done_callback(self._on_spider_task_done)
        except asyncio.CancelledError:
            logger.info("Engine", "crawl", f"{spider.name} 初始化已取消")
        except Exception as ex:
            logger.error(
                "Engine",
                "crawl",
                f"在执行 {spider.init.__qualname__} 时发生错误:<{ex.__class__.__name__}:{ex}>",
            )
        else:
            logger.info("Engine", "crawl", f"{spider.name} 初始化完成")
            self._queue.append(spider)
        finally:
            if spider in self._init_queue:
                self._init_queue.remove(spider)
            self._notify()

    def _on_spider_task_done(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.error(
                    "Engine",
                    "spider_task",
                    f"爬虫主任务发生未捕获异常:<{exc.__class__.__name__}:{exc}>",
                )
        self._notify()

    async def run(self, spiders: Iterable[BaseSpider], max_concurrent_spiders: int = 1) -> None:
        """推荐入口：按受控并发度顺序调度一批爬虫并运行至全部完成，防止大量画师同时排队争抢浏览器会话"""
        spider_list = list(spiders)
        if not spider_list:
            logger.warning("Engine", "run", "没有需要运行的爬虫任务")
            await self.aclose()
            return

        sem = asyncio.Semaphore(max(1, int(max_concurrent_spiders)))
        self._pending_spiders = len(spider_list)

        async def _feeder() -> None:
            for spider in spider_list:
                if self._closed:
                    self._pending_spiders = 0
                    self._notify()
                    break
                await sem.acquire()
                if self._closed:
                    self._pending_spiders = 0
                    sem.release()
                    self._notify()
                    break

                async def _run_one(sp: BaseSpider) -> None:
                    try:
                        await self.crawl(sp)
                        if sp.task is not None:
                            try:
                                await sp.task
                            except BaseException:
                                pass
                    finally:
                        self._pending_spiders = max(0, self._pending_spiders - 1)
                        sem.release()
                        self._notify()

                t = asyncio.create_task(_run_one(spider))
                self._crawl_tasks.add(t)
                t.add_done_callback(self._crawl_tasks.discard)

        feeder_task = asyncio.create_task(_feeder())
        self._crawl_tasks.add(feeder_task)
        feeder_task.add_done_callback(self._crawl_tasks.discard)

        await self.run_forever()

    async def run_forever(self) -> None:
        """
        主循环：在所有爬虫完成且所有下载/回调结束后退出。
        """
        self._loop = asyncio.get_running_loop()
        self._wakeup = asyncio.Event()
        BaseSpider._on_enqueue.append(self._notify)

        try:
            await asyncio.sleep(0)

            while True:
                if self._closed:
                    logger.info("Engine", "run_forever", "Engine._closed == True, 退出主循环")
                    break

                while self._can_dispatch():
                    spider, request = BaseSpider.dequeue_request()
                    if request is None or spider is None:
                        break
                    self._in_flight += 1
                    if spider not in self._downloading:
                        self._downloading[spider] = set()
                    self._downloading[spider].add(request)
                    task = asyncio.create_task(self._download(request, spider))
                    self._download_tasks.add(task)
                    task.add_done_callback(self._download_tasks.discard)

                for spider in list(self._queue):
                    if spider.done() and spider not in self._downloading:
                        self._queue.remove(spider)
                        try:
                            await call(spider.close)
                        except Exception as ex:
                            logger.error(
                                "Engine",
                                "run_forever",
                                f"在执行爬虫关闭函数时发生错误<{ex.__class__.__name__}:{ex}>",
                            )

                if (
                    self._pending_spiders == 0
                    and len(self._queue) == 0
                    and len(self._init_queue) == 0
                    and len(self._downloading) == 0
                    and self._in_flight == 0
                    and not BaseSpider.pending()
                ):
                    break

                self._wakeup.clear()
                if self._can_dispatch():
                    continue
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

            if self._closed:
                await self._cancel_active_tasks()
            else:
                logger.info("Engine", "run_forever", "所有爬虫任务完成, 退出主循环")

            await self.complete()
        except asyncio.CancelledError:
            self._closed = True
            await self._cancel_active_tasks()
            raise
        finally:
            try:
                BaseSpider._on_enqueue.remove(self._notify)
            except ValueError:
                pass
            await self.aclose()

    async def _cancel_active_tasks(self) -> None:
        for task in list(self._crawl_tasks):
            if not task.done():
                task.cancel()
        if self._crawl_tasks:
            await asyncio.gather(*list(self._crawl_tasks), return_exceptions=True)

        spider_tasks = []
        for spider in list(self._queue):
            if spider.task is not None and not spider.task.done():
                spider.task.cancel()
                spider_tasks.append(spider.task)
        if spider_tasks:
            await asyncio.gather(*spider_tasks, return_exceptions=True)

        BaseSpider.clear_waitings()
        for spider in list(self._queue):
            spider._queue.clear()
            try:
                await call(spider.close)
            except Exception as ex:
                logger.error("Engine", "shutdown", f"关闭爬虫 {spider.name} 失败: {ex}")
        self._queue.clear()

        for task in list(self._download_tasks):
            if not task.done():
                task.cancel()
        if self._download_tasks:
            await asyncio.gather(*list(self._download_tasks), return_exceptions=True)

    async def _download(self, request: Request, spider: BaseSpider) -> None:
        try:
            if request.save_path:
                response, bytes_written, actual_saved = await self.downloader.download_to_file_with_fallbacks(
                    request.request,
                    request.save_path,
                    request.fallback_targets,
                    follow_redirects=request.follow_redirects,
                )
                if self._closed:
                    return
                if actual_saved:
                    request.meta["saved_path"] = actual_saved
                wrapped = Response(
                    request,
                    response,
                    bytes_written=bytes_written,
                    saved_path=actual_saved if response.status_code == 200 else None,
                )
                try:
                    with self._parsings:
                        await call(request.callback, request, wrapped)
                except Exception as ex:
                    logger.error(
                        "Engine",
                        "_download",
                        f"在调用回调函数<{request.callback.__qualname__}>时发生错误:<{ex.__class__.__name__}:{ex}>",
                    )
            else:
                response = await self.downloader.send(
                    request.request,
                    stream=request.stream,
                    follow_redirects=request.follow_redirects,
                )
                try:
                    if self._closed:
                        return
                    try:
                        with self._parsings:
                            await call(request.callback, request, Response(request, response))
                    except Exception as ex:
                        logger.error(
                            "Engine",
                            "_download",
                            f"在调用回调函数<{request.callback.__qualname__}>时发生错误:<{ex.__class__.__name__}:{ex}>",
                        )
                finally:
                    if request.stream:
                        await response.aclose()
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            logger.error(
                "Engine",
                "_download",
                f"下载失败 <{ex.__class__.__name__}:{ex}>: {request.request.url}",
            )
            logger.debug("Engine", "_download", traceback.format_exc())
            if not self._closed and request.exception_callback is not None:
                try:
                    with self._parsings:
                        await call(request.exception_callback, request, ex)
                except Exception as cb_ex:
                    logger.error(
                        "Engine",
                        "_download",
                        f"在调用异常处理函数<{request.exception_callback.__qualname__}>时发生错误:<{cb_ex.__class__.__name__}:{cb_ex}>",
                    )
        finally:
            self._in_flight = max(0, self._in_flight - 1)
            downloading = self._downloading.get(spider)
            if downloading is not None:
                downloading.discard(request)
                if not downloading:
                    self._downloading.pop(spider, None)
            self._notify()

    async def complete(self) -> None:
        """
        等待所有正在进行的下载任务和解析回调完成
        """
        if self._download_tasks:
            await asyncio.gather(*list(self._download_tasks), return_exceptions=True)
        while len(self._parsings) > 0:
            await asyncio.sleep(0.05)

    async def aclose(self) -> None:
        unregister_on_exit(self._stop_callback)
        if not self.downloader.is_closed:
            await self.downloader.aclose()
