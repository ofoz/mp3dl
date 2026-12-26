"""合并相同的音源检索。每个请求独立接收事件、控制等待期限和取消订阅。"""
import queue
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field

from .workers import PoolBusy


@dataclass
class _Flight:
    listeners: set = field(default_factory=set)
    tracks: list = field(default_factory=list)
    future: Future | None = None


class SearchBroker:
    def __init__(self, ttl, cap, submit, search, error, valid):
        self.ttl = ttl
        self.cap = cap
        self._submit = submit
        self._search = search
        self._error = error
        self._valid = valid
        self._lock = threading.Lock()
        self._running = {}
        self._cache = OrderedDict()

    def _prune(self, now):
        # 固定有效期，命中不推迟到期时间，按完成时间从旧到新删除。
        while self._cache and next(iter(self._cache.values()))[0] + self.ttl <= now:
            self._cache.popitem(last=False)

    def prune(self):
        with self._lock:
            self._prune(time.monotonic())

    def _run(self, key, flight):
        # 工作线程可能已启动但仍在等全局名额，此时 Future.cancel() 无法取消。
        with self._lock:
            if not flight.listeners:
                self._running.pop(key)
                return
        source, keyword, profile = key

        def publish(track):
            with self._lock:
                flight.tracks.append(track)
                for listener in flight.listeners:
                    listener.put(('track', source, track))

        try:
            result = self._search(source, keyword, profile, publish)
            if not isinstance(result, dict) or not isinstance(result.get('tracks'), list):
                result = self._error(source, '音源返回格式异常')
        except Exception as err:
            result = self._error(source, str(err)[:160])
        with self._lock:
            self._running.pop(key)
            if flight.listeners and self.ttl and result.get('tracks') and not result.get('error'):
                now = time.monotonic()
                self._prune(now)
                self._cache[key] = (now, result)
                self._cache.move_to_end(key)
                if len(self._cache) > self.cap:
                    self._cache.popitem(last=False)
            for listener in flight.listeners:
                listener.put(('platform', source, result))
            flight.listeners.clear()

    def _join(self, key, listener, fresh):
        source = key[0]
        with self._lock:
            self._prune(time.monotonic())
            cached = self._cache.get(key)
            if cached and not fresh:
                stamp, result = cached
                if self._valid(result['tracks'], stamp):
                    for track in result['tracks']:
                        listener.put(('track', source, track))
                    listener.put(('platform', source, dict(result, elapsed=0)))
                    return None
                self._cache.pop(key)

            flight = self._running.get(key)
            if flight is None:
                flight = _Flight()
                try:
                    flight.future = self._submit(source, self._run, key, flight)
                except PoolBusy as err:
                    listener.put(('platform', source, self._error(source, str(err))))
                    return None
                self._running[key] = flight
            # 在同一把锁内回放和加入，保证晚到的用户既不漏歌也不重复收到歌曲。
            for track in flight.tracks:
                listener.put(('track', source, track))
            flight.listeners.add(listener)
            return flight

    @contextmanager
    def subscribe(self, keyword, sources, profile='mp3', *, fresh=False):
        listener = queue.SimpleQueue()
        joined = []
        try:
            for source in sources:
                key = (source, keyword.strip(), profile)
                flight = self._join(key, listener, fresh)
                if flight is not None:
                    joined.append((key, flight))
            yield listener
        finally:
            with self._lock:
                for key, flight in joined:
                    flight.listeners.discard(listener)
                    if not flight.listeners and flight.future and flight.future.cancel():
                        self._running.pop(key, None)
