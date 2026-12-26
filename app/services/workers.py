"""为搜索和歌单限制同时执行与排队的任务数。"""
import threading
from concurrent.futures import ThreadPoolExecutor


class PoolBusy(Exception):
    pass


class BoundedPool:
    def __init__(self, workers, prefix):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=prefix)
        # 除运行中的任务外，最多再排两批。
        self._slots = threading.BoundedSemaphore(workers * 3)

    def submit(self, fn, *args, wait=0):
        if not self._slots.acquire(timeout=wait):
            raise PoolBusy("当前请求较多，请稍后重试")
        try:
            future = self._pool.submit(fn, *args)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return future
