"""离线验证搜索复用、排队及缓存。所有音源仅返回模拟数据。"""
import sys
import threading
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import patch

from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.api import catalog
from app.services import platforms as p
from app.services.workers import BoundedPool
from musicdl.modules.utils import SongInfo

NE, KG, QQ = 'NeteaseMusicClient', 'KugouMusicClient', 'QQMusicClient'


def song(name, ext='mp3'):
    return SongInfo(identifier=name, song_name=name, ext=ext, download_url='https://example.invalid/')


class SharingTests(unittest.TestCase):
    def setUp(self):
        self.broker = p._make_search_broker()
        self.broker.ttl = 60
        self.broker.cap = 256
        self.release = threading.Event()
        self.enterContext(patch.multiple(p, SEARCHES=self.broker, TRACKS=p.TrackStore(cap=100),
                                         SEARCH_POOL=BoundedPool(16, 'test'), QQ_SEARCH_POOL=BoundedPool(3, 'qq'),
                                         _SEARCH_SLOTS=threading.BoundedSemaphore(16), client_session=nullcontext))
        self.check = self.enterContext(patch.object(catalog.ratelimit, 'check_search'))
        self.pages = self.enterContext(patch.object(p, '_search_pages', side_effect=self.parse))
        self.addCleanup(p.SEARCH_POOL._pool.shutdown)
        self.addCleanup(p.QQ_SEARCH_POOL._pool.shutdown)
        self.addCleanup(self.release.set)
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(catalog.bp)
        self.client = app.test_client()

    @staticmethod
    def parse(source, keyword, overrides, emit):
        emit(song(keyword))

    def test_ten_listeners_and_hot_cache(self):
        def delayed(*args):
            self.release.wait(5)
            self.parse(*args)

        self.pages.side_effect = delayed
        with ExitStack() as stack:
            queues = [stack.enter_context(self.broker.subscribe(' 合并 ', [NE, KG])) for _ in range(10)]
            self.assertEqual(len(self.broker._running), 2)
            self.release.set()
            for events in queues:
                got = [events.get(timeout=3)[:2] for _ in range(4)]
                self.assertCountEqual(got, [(kind, src) for src in (NE, KG) for kind in ('track', 'platform')])
        plain = self.client.get('/api/search?q=合并').get_json()
        self.assertEqual([r['count'] for r in plain['results']], [1, 1])
        stream = self.client.get('/api/search/stream?q=合并').get_data(as_text=True)
        self.assertEqual(stream.count('event: track'), 2)
        self.assertEqual(stream.count('event: platform'), 2)
        self.assertIn('event: done', stream)
        self.assertNotIn('example.invalid', stream)
        self.assertEqual(self.check.call_count, 2)
        self.assertEqual(self.pages.call_count, 2)

    def test_late_join_and_disconnect_without_cache(self):
        self.broker.ttl = 0

        def stream(source, keyword, overrides, emit):
            emit(song('甲'))
            self.release.wait(5)
            emit(song('乙'))

        self.pages.side_effect = stream
        with ExitStack() as late:
            with self.broker.subscribe('测试', [NE]) as first:
                self.assertEqual(first.get(timeout=3)[2]['song_name'], '甲')
                second = late.enter_context(self.broker.subscribe('测试', [NE]))
                self.assertEqual(second.get(timeout=3)[2]['song_name'], '甲')
            self.release.set()
            self.assertEqual(second.get(timeout=3)[2]['song_name'], '乙')
            self.assertEqual(second.get(timeout=3)[2]['count'], 2)
            self.assertTrue(first.empty())
        self.assertEqual(self.pages.call_count, 1)
        p.search_all('测试', [NE])
        self.assertEqual(self.pages.call_count, 2)

    def test_expiry_and_capacity(self):
        self.broker.cap = 2
        with patch.object(p.time, 'monotonic', return_value=100) as clock:
            p.search_all('甲', [NE])
            clock.return_value = 159
            p.search_all('甲', [NE])
            self.assertEqual(self.pages.call_count, 1)
            clock.return_value = 160
            p.search_all('甲', [NE])
            self.assertEqual(self.pages.call_count, 2)
            for word in ['乙', '丙', '乙', '甲']:
                p.search_all(word, [NE])
            self.assertEqual(self.pages.call_count, 5)
            clock.return_value = 220
            self.broker.prune()
            self.assertFalse(self.broker._cache)

    def test_invalidated_tracks_and_fresh_queries(self):
        p.TRACKS.cap = 1
        p.search_all('甲', [NE])
        p.TRACKS.put(song('乙'), NE)
        p.search_all('甲', [NE])
        self.assertEqual(self.pages.call_count, 2)
        p.TRACKS.put(song('甲', 'flac'), NE)
        p.search_all('甲', [NE])
        p.search_all('甲', [NE], profile='flac')
        p.search_all('甲', [NE], profile='flac', fresh=True)
        p.search_specific(NE, '甲', 'flac')
        self.assertEqual(self.pages.call_count, 6)

    def test_error_and_empty_are_retried(self):
        self.pages.side_effect = [RuntimeError('模拟异常'), None]
        self.assertIn('error', p.search_all('甲', [NE])[0])
        self.assertEqual(p.search_all('甲', [NE])[0]['count'], 0)
        self.pages.side_effect = self.parse
        self.assertEqual(p.search_all('甲', [NE])[0]['count'], 1)
        self.assertEqual(self.pages.call_count, 3)

    def test_last_listener_cancels_waiting_search(self):
        with patch.object(p, '_SEARCH_SLOTS', threading.BoundedSemaphore(1)) as slots:
            with slots:
                with self.broker.subscribe('取消', [NE]):
                    flight = next(iter(self.broker._running.values()))
                with patch.object(p, 'source_timeout', return_value=0.05):
                    with self.assertRaises(TimeoutError):
                        p.search_specific(QQ, '超时')
            if not flight.future.cancelled():
                flight.future.result(3)
        self.pages.assert_not_called()
        self.assertFalse(self.broker._running)

    def test_qq_isolated_and_counted_in_total(self):
        qq_ready, full = threading.Event(), threading.Event()
        lock = threading.Lock()
        active = qq = peak = qq_peak = 0

        def slow(source):
            nonlocal active, qq, peak, qq_peak
            with lock:
                active += 1
                qq += source == QQ
                peak, qq_peak = max(peak, active), max(qq_peak, qq)
                if qq == 3:
                    qq_ready.set()
                if active == 16:
                    full.set()
            self.release.wait(5)
            with lock:
                active -= 1
                qq -= source == QQ

        pending = [p._submit_search(QQ, slow, QQ) for _ in range(4)]
        self.assertTrue(qq_ready.wait(3))
        self.assertFalse(pending[-1].running())
        self.assertEqual(p._submit_search(NE, int, 7).result(2), 7)
        pending.extend(p._submit_search(KG, slow, KG) for _ in range(16))
        self.assertTrue(full.wait(3))
        self.release.set()
        for future in pending:
            future.result(3)
        self.assertEqual((peak, qq_peak), (16, 3))


if __name__ == '__main__':
    unittest.main()
