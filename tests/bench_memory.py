"""Linux 离线内存对比，使用临时目录、模拟曲目和本地静音数据。"""
import gc
import os
import sys
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def report(stage):
    gc.collect()
    values = {line.split(':')[0]: int(line.split()[1]) / 1024
              for line in Path('/proc/self/status').read_text().splitlines()
              if line.startswith(('VmRSS:', 'VmHWM:'))}
    print(f"{stage}  当前 {values['VmRSS']:.1f} MiB  峰值 {values['VmHWM']:.1f} MiB")


def run(tmp):
    os.environ.update(MP3DL_STORAGE=tmp, MP3DL_DB=tmp + '/test.db', MP3DL_MUSICDL_DIR=tmp + '/work',
                      MUSICDL_SRC=str(ROOT / 'vendor'), MP3DL_ADMIN_EMAIL='', MP3DL_ADMIN_PASSWORD='',
                      MP3DL_TRACK_CACHE_CAP='4000')
    from run import app
    from app.services import jobs, pipeline, platforms
    from musicdl.modules.utils import SongInfo

    assert app.test_client().get('/api/platforms').status_code == 200
    report('冷启动')

    def client(source):
        barrier.wait(timeout=10)
        assert platforms.get_client(source).source == source

    for count in (2, 8, 8, 8):
        barrier = threading.Barrier(count)
        with ThreadPoolExecutor(count) as pool:
            list(pool.map(client, platforms.DEFAULT_SOURCES * (count // 2)))
    report('并发初始化')

    for i in range(4000):
        track = SongInfo(identifier=str(i), song_name=f'样本{i}', lyric=str(i).zfill(1024),
                         raw_data={'test': str(i).zfill(8192)}, download_url='https://example.invalid/' + str(i))
        platforms.TRACKS.put(track, platforms.DEFAULT_SOURCES[0])
    report('缓存 4000 条')

    def silence(url, path, source, song):
        with wave.open(path, 'wb') as wav:
            wav.setparams((2, 2, 44100, 0, 'NONE', ''))
            for _ in range(10):
                wav.writeframes(bytes(44100 * 4))

    def encode(i):
        track = SongInfo(identifier=str(i), song_name=f'静音{i}', ext='wav', download_url='local')
        row = pipeline.ensure_file(track, 'QQMusicClient')
        assert row and row['size'] > 0

    with patch.object(pipeline, 'fetch_to_file', silence):
        list(jobs.EXECUTOR.map(encode, range(6)))
    report('缓存满载并完成 6 次静音转码')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, patch('socket.socket.connect', side_effect=AssertionError('禁止联网')):
        run(tmp)
