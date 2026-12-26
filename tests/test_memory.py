"""内存与并发回归。使用模拟音源，禁止发起实际音频请求。"""
import gc
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from requests import Response

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.api import catalog, playlists as playlist_api
from app.config import Config
from app.services import direct, pipeline, platforms, playlists, quality
from app.services.workers import BoundedPool, PoolBusy
from musicdl.modules.utils import SongInfo

NE, KG, QQ = 'NeteaseMusicClient', 'KugouMusicClient', 'QQMusicClient'


def song(i=1):
    return SongInfo(identifier=str(i), song_name='测试' + str(i), singers='甲', album='专辑',
                    ext='mp3', file_size_bytes=1024, duration_s=10, lyric='测试文本',
                    download_url='https://example.invalid/test', download_url_status={'ok': True},
                    default_download_headers={'Referer': 'https://example.invalid/'},
                    default_download_cookies={'test': 'sample'}, raw_data={'unused': bytearray(65536)})


class CacheTests(unittest.TestCase):
    def test_snapshot(self):
        store = platforms.TrackStore()
        original = song()
        ref = weakref.ref(original)
        key = store.put(original, NE)
        cached, src = store.get(key)
        self.assertEqual(platforms.track_payload(original, NE), platforms.track_payload(cached, src))
        self.assertEqual(cached.download_url, original.download_url)
        self.assertEqual(cached.lyric, original.lyric)
        original.default_download_headers.clear()
        original.default_download_cookies.clear()
        self.assertTrue(cached.default_download_headers)
        self.assertTrue(cached.default_download_cookies)
        del original
        gc.collect()
        self.assertIsNone(ref())
        self.assertFalse(hasattr(cached, 'raw_data'))
        self.assertFalse(hasattr(cached, 'download_url_status'))

    def test_expiry_and_replacement(self):
        store = platforms.TrackStore(cap=2, ttl=30)
        with patch.object(platforms.time, 'monotonic', return_value=10) as now:
            a = store.put(song(1), NE)
            b = store.put(song(2), NE)
            now.return_value = 20
            store.put(song(1), NE)
            now.return_value = 30
            c = store.put(song(3), NE)
            self.assertIsNone(store.get(b))
            now.return_value = 50
            store.prune()
            self.assertEqual(list(store._data), [c])
            self.assertIsNone(store.get(a))
            now.return_value = 61
            self.assertIsNone(store.get(c))

    def test_other_caches(self):
        now = time.time()
        with patch.object(playlists, '_tasks', {'new': {'started': now}, 'old': {'started': 0}}), \
             patch.object(direct, '_cors_cache', {'new': (True, now), 'old': (True, 0)}):
            playlists.prune()
            direct.prune()
            self.assertEqual(list(playlists._tasks), ['new'])
            self.assertEqual(list(direct._cors_cache), ['new'])


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.pool = BoundedPool(1, 'test')
        self.addCleanup(self.pool._pool.shutdown)
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.enterContext(patch.object(platforms, 'SEARCH_POOL', self.pool))
        self.enterContext(patch.object(platforms, 'QQ_SEARCH_POOL', self.pool))
        self.enterContext(patch.object(platforms, 'TRACKS', platforms.TrackStore()))
        self.enterContext(patch.object(platforms, 'SEARCHES', platforms._make_search_broker()))
        self.enterContext(patch.object(playlists, '_tasks', {}))
        self.enterContext(patch.object(catalog.ratelimit, 'check_search'))
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(catalog.bp)
        app.register_blueprint(playlist_api.bp)
        self.client = app.test_client()

    def fill(self):
        return [self.pool.submit(self.release.wait, 5) for _ in range(3)]

    def test_limits_cancel_and_error(self):
        running, queued, last = self.fill()
        with self.assertRaises(PoolBusy):
            self.pool.submit(int, 1)
        self.assertTrue(queued.cancel())
        failure = self.pool.submit(int, 'x')
        self.release.set()
        self.assertTrue(running.result(2))
        self.assertTrue(last.result(2))
        with self.assertRaises(ValueError):
            failure.result(2)
        self.assertEqual(self.pool.submit(int, 7).result(2), 7)

    def test_overload_response(self):
        self.fill()
        data = self.client.get('/api/search?q=test').get_json()
        self.assertTrue(all('稍后重试' in x['error'] for x in data['results']))
        stream = self.client.get('/api/search/stream?q=test').get_data(as_text=True)
        self.assertIn('稍后重试', stream)
        self.assertIn('event: done', stream)
        with patch.object(playlists, 'PARSE_POOL', self.pool):
            response = self.client.post('/api/playlist/parse', json={'url': 'https://music.163.com/playlist?id=1'})
            self.assertEqual(response.status_code, 503)
            self.assertFalse(playlists._tasks)

    def test_parse_failure_and_success(self):
        with patch.object(playlists, 'PARSE_POOL', self.pool), patch.object(playlists, '_clean_title', return_value='模拟'), \
             patch.object(platforms, 'get_client') as client:
            client.return_value.parseplaylist.side_effect = [RuntimeError('解析异常'), [song(), song()]]
            tasks = [playlists.start_parse('https://music.163.com/playlist?id=1') for _ in range(2)]
            self.pool.submit(int, 1).result(3)
            self.assertEqual(playlists.get_parse(tasks[0])['status'], 'failed')
            self.assertEqual(playlists.get_parse(tasks[1])['total'], 1)
            self.assertEqual(client.return_value.session.close.call_count, 2)

    def test_search_modes(self):
        quality.init()
        seen = []

        def parse(client, keyword, url, overrides, output, progress):
            seen.append((client.source, threading.current_thread().name, list(quality._proxies[NE])))
            output.extend([song(), song()])

        with patch('musicdl.modules.sources.netease.NeteaseMusicClient._search', parse), \
             patch('musicdl.modules.sources.kugou.KugouMusicClient._search', parse), \
             patch('musicdl.modules.sources.qq.QQMusicClient._search', parse), \
             patch.object(catalog, '_health_cache', {'ts': 0, 'data': None}):
            plain = self.client.get('/api/search?q=test').get_json()
            self.assertEqual([r['count'] for r in plain['results']], [1, 1])
            stream = self.client.get('/api/search/stream?q=test&platforms=' + QQ).get_data(as_text=True)
            self.assertEqual(stream.count('event: track'), 1)
            self.assertLess(stream.index('event: track'), stream.index('event: platform'))
            self.assertNotIn('example.invalid', stream)
            self.assertEqual(platforms.search_specific(NE, 'test', 'flac')['count'], 1)
            self.assertEqual(seen[-1][2], quality.PROFILES[NE]['flac'])
            self.assertTrue(self.client.get('/api/health').get_json()['ok'])
            self.assertEqual(seen[-1][2], quality.PROFILES[NE]['mp3'])
            self.assertTrue(all(name.startswith('test') for _, name, _ in seen))

    def test_source_parsers_with_offline_responses(self):
        # 只替换网络边界，实际调用三个平台的分页构造、响应解析和列表钩子。
        bodies = {
            NE: {'result': {'songs': [{}]}},
            KG: {'data': {'lists': [{}]}},
            QQ: {'music.search.SearchCgiService.DoSearchForQQMusicMobile':
                 {'data': {'body': {'item_song': [{}]}}}},
        }
        for source, body in bodies.items():
            with self.subTest(source=source):
                client = platforms.get_client(source)
                response = Response()
                response.status_code = 200
                response._content = json.dumps(body).encode()
                with (
                    patch.object(platforms, 'get_client', return_value=client),
                    patch.object(client, 'get', return_value=response),
                    patch.object(client, 'post', return_value=response),
                    patch.object(client, '_parsewiththirdpartapis', return_value=song()),
                    patch.object(client, '_parsewithofficialapiv1', return_value=song()),
                ):
                    result = platforms.search_specific(source, '测试')
                    self.assertEqual(result['count'], 1)
                    self.assertEqual(result['tracks'][0]['track_key'], source + ':1')

    def test_playlist_limits_during_parse(self):
        cases = [
            (NE, 'https://music.163.com/#/playlist?id=1',
             {'playlist': {'name': '测试', 'trackIds': [{'id': 1}, {'id': 2}]}}),
            (KG, 'https://www.kugou.com/yy/special/single/1.html',
             {'data': {'count': 50, 'info': [{'hash': '1'}, {'hash': '2'}]}}),
            (QQ, 'https://y.qq.com/n/ryqq/playlist/1',
             {'cdlist': [{'songlist': [{'mid': '1'}, {'mid': '2'}]}]}),
        ]
        root = self.enterContext(tempfile.TemporaryDirectory())
        for source, url, body in cases:
            with self.subTest(source=source), platforms.client_session(source) as client:
                client.max_playlist_tracks = 1
                client.work_dir = root
                response = Response()
                response.status_code = 200
                response.url = url
                response._content = json.dumps(body).encode()
                with (
                    patch.object(client.session, 'head', return_value=response),
                    patch.object(client, 'get', return_value=response) as get,
                    patch.object(client, 'post', return_value=response),
                    patch.object(client, '_parsewiththirdpartapis', return_value=song()) as parse,
                    patch.object(client, '_parsewithofficialapiv1', return_value=song()),
                ):
                    self.assertEqual(len(client.parseplaylist(url)), 1)
                    if source == NE:
                        self.assertEqual(parse.call_count, 1)
                    else:
                        self.assertEqual(get.call_count, 1)

    def test_disconnect_cancels_queued_source(self):
        calls = []

        def fake(source, keyword, profile, on_track):
            calls.append(source)
            on_track({'track_key': '1'})
            self.release.wait(5)
            return {'tracks': []}

        with patch.object(platforms, 'search_stream', fake):
            response = self.client.get('/api/search/stream?q=test', buffered=False)
            chunks = iter(response.response)
            self.assertIn(b'event: start', next(chunks))
            self.assertIn(b'event: track', next(chunks))
            response.close()
            self.release.set()
            self.pool.submit(int, 1).result(2)
            self.assertEqual(len(calls), 1)

    def test_transcode_slots(self):
        active = peak = 0
        lock = threading.Lock()
        ready = threading.Barrier(3)

        def fake_fetch(*args):
            ready.wait(3)

        def convert(*args):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return False

        def work(i):
            track = song(i)
            track.ext = 'wav'
            with self.assertRaises(pipeline.DownloadFailed):
                pipeline.ensure_file(track, QQ)

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.multiple(Config, CACHE_DIR=root / 'cache', TMP_DIR=root / 'tmp'), \
             patch.object(pipeline.db, 'get_file', return_value=None), \
             patch.object(pipeline, '_TRANSCODE_SLOTS', threading.BoundedSemaphore(1)), \
             patch.object(pipeline, 'fetch_to_file', fake_fetch), \
             patch.object(pipeline.transcode, 'to_mp3', convert), ThreadPoolExecutor(3) as executor:
            list(executor.map(work, range(3)))
        self.assertEqual(peak, 1)
        self.assertFalse(list((root / 'tmp').iterdir()))


class ImportTests(unittest.TestCase):
    def test_lazy_imports_and_agents(self):
        script = '''
import sys
from unittest.mock import patch
from run import app
from app.services import platforms
from musicdl.modules.utils import SongInfo
from musicdl.modules.sources import base
assert app.test_client().get('/api/platforms').status_code == 200
assert 'musicdl.modules.sources.qq' not in sys.modules
assert len(base._USER_AGENTS) == 32
with patch.object(base, 'UserAgent', side_effect=AssertionError('重复加载')):
    for src in platforms.ENABLED_SOURCES:
        with platforms.client_session(src) as client:
            assert client.source == src
assert SongInfo(download_url='https://example.invalid', download_url_status={'ok': True}).with_valid_download_url
for name in ('av', 'musicdl.modules.sources.kuwo', 'musicdl.modules.utils.tidalutils', 'musicdl.modules.utils.appleutils'):
    assert name not in sys.modules, name
'''
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, MP3DL_STORAGE=tmp, MP3DL_DB=tmp + '/test.db', MP3DL_MUSICDL_DIR=tmp + '/work',
                       MUSICDL_SRC=str(ROOT / 'vendor'), MP3DL_ADMIN_EMAIL='', MP3DL_ADMIN_PASSWORD='')
            subprocess.run([sys.executable, '-c', script], cwd=ROOT, env=env, check=True, timeout=30)


if __name__ == '__main__':
    unittest.main()
