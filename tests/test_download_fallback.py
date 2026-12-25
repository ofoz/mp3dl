"""离线回归：使用临时 SQLite、虚构曲目和本地生成的静音文件。"""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from flask import Flask, g

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import db
from app.api import admin, download, playlists
from app.api import jobs as jobs_api
from app.config import Config
from app.services import direct, jobs, pipeline, platforms, pricing

NE, KG, QQ = 'NeteaseMusicClient', 'KugouMusicClient', 'QQMusicClient'


def song(url, name='测试曲', artist='甲', ext='mp3', ident='1'):
    return SimpleNamespace(song_name=name, singers=artist, identifier=ident, ext=ext,
                           download_url=url, album='', lyric='', cover_url='', file_size='',
                           file_size_bytes=0, duration='', duration_s=0)


class DownloadFallback(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(Config, STORAGE_DIR=root, TMP_DIR=root / 'tmp',
            DB_PATH=root / 'test.db', CACHE_DIR=root / 'cache', MUSICDL_WORK_DIR=root / 'work',
            PRICE_CREDIT_MP3=10, PRICE_CREDIT_TRANSCODE=12, PRICE_CREDIT_FLAC=50,
            FREE_DAILY_TRACKS=1, BILLING_ENABLED=True, MP3_BROWSER_FIRST=True))
        self.enterContext(patch.object(db, '_local', threading.local()))
        self.enterContext(patch.object(platforms, 'TRACKS', platforms.TrackStore()))
        db.init_db()
        self.addCleanup(db.get_conn().close)
        self.uid = db.create_user('test@example.invalid', '').lastrowid
        db.add_credits(self.uid, 100)
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(download.bp)
        app.register_blueprint(playlists.bp)
        app.register_blueprint(admin.bp)
        app.register_blueprint(jobs_api.bp)

        @app.before_request
        def login():
            g.user = db.get_user(self.uid) if self.uid else None

        self.client = app.test_client()
        self.sources = {}
        self.searched = []
        self.attempted = []
        self.enterContext(patch.object(platforms, 'search_specific', self.search))
        self.enterContext(patch.object(jobs.EXECUTOR, 'submit', lambda fn, *args: fn(*args)))
        self.enterContext(patch.object(direct, 'prepare', lambda url, *_: (url, True)))
        self.enterContext(patch.object(pipeline, 'fetch_to_file', self.fetch))

    def search(self, source, keyword, profile):
        self.searched.append((source, profile))
        results = self.sources.get(source, [])
        if isinstance(results, Exception):
            raise results
        return {'tracks': [{'track_key': platforms.TRACKS.put(s, source)} for s in results]}

    def fetch(self, url, path, source, info):
        self.attempted.append(url)
        if url.startswith('bad'):
            Path(path).write_bytes(b'incomplete')
            raise pipeline.DownloadFailed('HTTP 403')
        if url == 'html':
            Path(path).write_bytes(b'<html>' * 5000)
        else:
            with wave.open(path, 'wb') as wav:
                wav.setparams((1, 2, 44100, 0, 'NONE', ''))
                wav.writeframes(bytes(88200))
        return Path(path).stat().st_size

    def post(self, path='/api/download', **data):
        response = self.client.post(path, json=data)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def result(self, body):
        job = jobs.job_detail(body['job_id'])
        charges = db.get_charges_by_ref(job['id'] + ':0')
        self.assertEqual(len(charges), 1)
        return job['items'][0], charges[0]

    def downloads(self, **params):
        response = self.client.get('/api/admin/downloads', query_string=params)
        self.assertEqual(response.status_code, 200)
        return response.json

    def test_admin_downloads_browser_batch_and_filters(self):
        url = '/api/admin/downloads'
        self.assertEqual(self.client.get(url).status_code, 403)
        with patch.object(self, 'uid', None):
            self.assertEqual(self.client.get(url).status_code, 401)
        db.execute("UPDATE users SET nickname='小明' WHERE id=?", (self.uid,))
        keys = [platforms.TRACKS.put(song('https://example.invalid/' + n, name=n, artist=a, ident=n), source)
                for n, a, source in [('晨曲', '甲', NE), ('夜曲', '乙', KG)]]
        ready = self.post('/api/download/batch/direct', track_keys=keys)['ready']
        for entry in ready:
            for _ in range(2):
                self.assertEqual(self.client.get(entry['url']).status_code, 302)
        self.uid = db.create_user('admin@example.invalid', '', is_admin=1).lastrowid
        data = self.downloads(limit=1)
        self.assertEqual(data['total'], 2)
        self.assertEqual({p['key'] for p in data['platforms']}, {NE, KG, QQ})
        paid, = data['downloads']
        self.assertEqual((paid['nickname'], paid['email']), ('小明', 'test@example.invalid'))
        self.assertEqual((paid['song_name'], paid['singers'], paid['category'], paid['credits']),
                         ('夜曲', '乙', 'paid', 10))
        self.assertTrue(paid['created_at'])
        self.assertNotIn('ip', paid)
        self.assertEqual(paid['platform_label'], '酷狗音乐')
        self.assertEqual(self.downloads(category='paid', q='乙', platform=KG)['downloads'], [paid])
        self.assertEqual(self.downloads(category='paid', platform=NE)['total'], 0)
        self.assertEqual(self.downloads(category='free', q='夜曲')['total'], 0)
        self.assertEqual(self.downloads(q='小明')['total'], 2)
        free, = self.downloads(q='test@', offset=1)['downloads']
        self.assertEqual(free['platform_label'], '网易云音乐')
        self.assertEqual((free['song_name'], free['category'], free['credits']), ('晨曲', 'free', 0))
        self.assertEqual(self.client.get('/api/admin/stats').json['downloads'], 2)

    def test_admin_downloads_omit_refunded_redirect(self):
        db.execute('UPDATE users SET is_admin=1 WHERE id=?', (self.uid,))
        key = platforms.TRACKS.put(song('https://example.invalid/fail'), NE)
        first = self.post(track_key=key)
        self.assertEqual(self.client.get(first['url']).status_code, 302)
        self.assertEqual(self.downloads()['total'], 1)
        with patch.object(pipeline, 'ensure_file', side_effect=pipeline.DownloadFailed('失败')):
            self.post(track_key=key, reuse_charge_id=first['charge_id'])
        self.assertEqual(self.downloads()['total'], 0)
        self.assertEqual(self.client.get('/api/admin/stats').json['downloads'], 0)

    def test_same_id_new_url(self):
        key = platforms.TRACKS.put(song('bad'), NE)
        self.sources[NE] = [song('new', ext='wav')]
        result, charge = self.result(self.post(track_key=key, mode='direct'))
        self.assertEqual(self.attempted, ['bad', 'new'])
        self.assertEqual(self.searched, [(NE, 'mp3')])
        self.assertEqual((result['source_used'], charge['kind']), (NE, 'free'))
        self.assertEqual(list(Config.TMP_DIR.iterdir()), [])
        self.assertTrue(result['file_id'])

    def test_browser_reuse_keeps_free_quota_on_qq(self):
        key = platforms.TRACKS.put(song('https://example.invalid/a'), NE)
        first = self.post(track_key=key)
        self.assertEqual(first['mode'], 'browser')
        self.assertEqual(self.client.get(first['url']).status_code, 302)
        self.sources[NE] = TimeoutError()
        self.sources[KG] = [song('wrong', artist='乙'), song('other', name='测试曲 (Live)', ident='2')]
        self.sources[QQ] = [song('ok', ext='wav')]
        data = dict(track_key=key, mode='server', reuse_charge_id=first['charge_id'])
        result, charge = self.result(self.post(**data))
        self.assertEqual(self.attempted, ['https://example.invalid/a', 'ok'])
        self.assertEqual((result['source_used'], charge['platform']), (QQ, QQ))
        self.assertEqual((charge['kind'], charge['amount'], charge['status']), ('free', 1, 'committed'))
        self.assertEqual((pricing.free_left(self.uid), db.get_credits(self.uid)), (0, 100))
        self.assertFalse(db.query('SELECT * FROM credit_ledger'))
        self.assertEqual(self.client.post('/api/download', json=data).status_code, 409)
        self.assertEqual(db.one('SELECT count(*) n FROM charges')['n'], 1)
        db.execute('UPDATE users SET is_admin=1 WHERE id=?', (self.uid,))
        with self.client.get('/api/files/' + result['file_id']) as response:
            self.assertEqual(response.status_code, 200)
        record, = self.downloads()['downloads']
        self.assertEqual((record['category'], record['singers']), ('free', '甲'))
        self.assertEqual((record['platform'], record['platform_label']), (QQ, 'QQ音乐'))
        self.assertEqual(self.downloads(platform=NE)['total'], 0)
        self.assertEqual(self.downloads(platform=QQ, category='free')['total'], 1)

    def test_playlist_missing_link_and_free_fallback(self):
        key = platforms.TRACKS.put(song(''), QQ)
        self.sources[NE] = [song('ok', ext='wav')]
        item, charge = self.result(self.post('/api/playlist/download', track_keys=[key]))
        self.assertEqual((item['source_used'], charge['platform'], charge['kind']), (NE, NE, 'free'))
        self.assertEqual((db.get_credits(self.uid), pricing.free_left(self.uid)), (100, 0))
        self.assertEqual(self.searched, [(QQ, 'mp3'), (NE, 'mp3')])

    def test_lossless_and_failed_batch(self):
        key = platforms.TRACKS.put(song('lossy'), NE)
        self.sources = {NE: [song('lossy')], KG: [song('html', ext='flac')], QQ: [song('ok', ext='wav')]}
        item, charge = self.result(self.post(track_key=key, quality='flac'))
        self.assertEqual(self.attempted, ['html', 'ok'])
        self.assertEqual((item['source_used'], charge['amount'], charge['platform']), (QQ, 50, QQ))
        self.assertEqual(self.searched, [(NE, 'flac'), (KG, 'flac'), (QQ, 'flac')])
        self.sources.clear()
        params = dict(track_keys=[key], quality='flac')
        prep = self.post('/api/download/batch/direct', **params)
        self.assertFalse(prep['ready'])
        self.assertEqual(len(prep['need_server']), 1)
        item, charge = self.result(self.post('/api/download/batch', **params))
        self.assertEqual((item['status'], charge['status']), ('failed', 'refunded'))
        self.assertIn('已退回', item['error'])
        self.assertFalse(pricing.refund(charge['id']))
        self.assertEqual(db.get_credits(self.uid), 50)
        self.assertEqual(len(db.query("SELECT * FROM credit_ledger WHERE kind='refund'")), 1)

    def test_reused_free_batch_can_switch_to_qq_without_credits(self):
        db.add_credits(self.uid, -100)
        key = platforms.TRACKS.put(song('bad'), NE)
        ready = self.post('/api/download/batch/direct', track_keys=[key])['ready'][0]
        self.sources[QQ] = [song('ok', ext='wav')]
        result, charge = self.result(self.post('/api/download/batch', track_keys=[key],
                                                reuse_charge_ids={key: ready['charge_id']}))
        self.assertEqual(charge['id'], ready['charge_id'])
        self.assertTrue(result['file_id'])
        self.assertEqual((result['source_used'], charge['kind'], charge['status']), (QQ, 'free', 'committed'))
        self.assertEqual((pricing.free_left(self.uid), db.get_credits(self.uid)), (0, 0))
        self.assertFalse(db.query('SELECT * FROM credit_ledger'))
        self.assertEqual(db.one("SELECT SUM(amount) n FROM rate_events WHERE action='daily_tracks'")['n'], 1)

    def test_all_failed_refunds_free_quota_once(self):
        key = platforms.TRACKS.put(song('bad'), NE)
        result, charge = self.result(self.post(track_key=key, mode='server'))
        self.assertEqual(self.searched, [(NE, 'mp3'), (KG, 'mp3'), (QQ, 'mp3')])
        self.assertEqual((result['status'], charge['kind'], charge['status']), ('failed', 'free', 'refunded'))
        self.assertEqual((pricing.free_left(self.uid), db.get_credits(self.uid)), (1, 100))
        self.assertTrue(db.take_free_quota(self.uid, pricing.today(), 1))
        self.assertFalse(pricing.refund(charge['id']))
        self.assertEqual(pricing.free_left(self.uid), 0)
        self.assertFalse(db.query('SELECT * FROM credit_ledger'))

    def test_paid_fallback_insufficient_refunds_original_charge(self):
        db.take_free_quota(self.uid, pricing.today(), 1)
        db.add_credits(self.uid, -90)
        key = platforms.TRACKS.put(song('bad'), NE)
        self.sources[QQ] = [song('ok', ext='wav')]
        result, charge = self.result(self.post(track_key=key, mode='server'))
        self.assertIn('积分不足', result['error'])
        self.assertFalse(result['file_id'])
        self.assertEqual((charge['status'], pricing.free_left(self.uid)), ('refunded', 0))
        self.assertEqual(db.get_credits(self.uid), 10)
        self.assertEqual([r['delta'] for r in db.query('SELECT delta FROM credit_ledger ORDER BY id')], [-10, 10])

    def test_partial_batch_only_returns_failed_charge(self):
        keys = [platforms.TRACKS.put(song(url, name=title, ident=title, ext='wav'), QQ)
                for url, title in [('ok', '甲曲'), ('bad', '乙曲')]]
        body = self.post('/api/download/batch', track_keys=keys)
        job = jobs.job_detail(body['job_id'])
        self.assertEqual(job['refunded'], 1)
        self.assertEqual((job['status'], job['finished'], job['failed']), ('partial', 1, 1))
        self.assertEqual([c['status'] for c in db.query('SELECT * FROM charges ORDER BY id')],
                         ['committed', 'refunded'])
        self.assertEqual(db.get_credits(self.uid), 88)
        self.assertEqual(self.searched, [(QQ, 'mp3'), (NE, 'mp3'), (KG, 'mp3')])
        with self.client.get(f"/api/jobs/{job['id']}/zip") as response:
            self.assertEqual(response.status_code, 200)
        db.execute('UPDATE users SET is_admin=1 WHERE id=?', (self.uid,))
        record, = self.downloads()['downloads']
        self.assertEqual((record['song_name'], record['category'], record['credits']), ('甲曲', 'paid', 12))

    def test_no_free_quota_only_charges_price_difference(self):
        db.take_free_quota(self.uid, pricing.today(), 1)
        key = platforms.TRACKS.put(song('bad'), NE)
        self.sources[QQ] = [song('ok', ext='wav')]
        item, charge = self.result(self.post(track_key=key, mode='server'))
        self.assertEqual((item['source_used'], charge['amount']), (QQ, 12))
        self.assertEqual([r['delta'] for r in db.query('SELECT delta FROM credit_ledger ORDER BY id')], [-10, -2])
        self.assertEqual(db.get_credits(self.uid), 88)

    def test_zero_price_fallback_stays_free(self):
        key = platforms.TRACKS.put(song('bad'), NE)
        self.sources[QQ] = [song('ok', ext='wav')]
        with patch.multiple(Config, FREE_DAILY_TRACKS=0, PRICE_CREDIT_MP3=0):
            item, charge = self.result(self.post(track_key=key, mode='server'))
        self.assertEqual((item['source_used'], charge['kind'], charge['amount']), (QQ, 'credit', 0))
        self.assertFalse(db.query('SELECT * FROM credit_ledger'))

    def test_disabled_billing(self):
        key = platforms.TRACKS.put(song('bad'), NE)
        self.sources[QQ] = [song('ok', ext='wav')]
        with patch.object(Config, 'BILLING_ENABLED', False):
            item, charge = self.result(self.post('/api/download/batch', track_keys=[key]))
        self.assertEqual((item['status'], charge['platform'], charge['amount']), ('done', QQ, 0))
        self.assertEqual((db.get_credits(self.uid), pricing.free_left(self.uid)), (100, 1))


if __name__ == '__main__':
    unittest.main()
