"""平台注册表 + 音源会话 + 并发搜索 + 曲目会话缓存"""
import queue
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass

from rich.progress import Progress

from . import musicdl_env  # noqa: F401
from . import pricing, quality
from .tagger import usable_cover
from .searches import SearchBroker
from .workers import BoundedPool
from ..config import Config

from musicdl.modules.sources import BuildMusicClient  # noqa: E402
from musicdl.modules.utils import usesearchheaderscookies  # noqa: E402

# 国内主流平台
# enabled=False 表示已下线：不参与搜索、不展示、不可下载。
# 保留定义是为了歌单链接能识别出「这个平台已下线」，而不是笼统报「不支持该链接」。
PLATFORMS = {
    "NeteaseMusicClient": {
        "label": "网易云音乐", "short": "网易云", "color": "#e5484d",
        "playlist": True, "default": True,
    },
    # 保留但默认不选中：只返回 ogg/flac（需要服务端转码才能交付 mp3），无法走浏览器直连。
    # 用户主动勾选才参与搜索。timeout 给到 150s，避免用户勾选后拿不到结果。
    # transcode=True：必然过服务器转码，所以按「服务端转码」价计费，不吃每日免费额度。
    "QQMusicClient": {
        "label": "QQ音乐", "short": "QQ", "color": "#31c27c",
        "playlist": True, "default": False,
        "timeout": 150, "transcode": True,
    },
    "KugouMusicClient": {
        "label": "酷狗音乐", "short": "酷狗", "color": "#2ba3ec",
        "playlist": True, "default": True,
    },
    # 已下线：CDN 不给 CORS，浏览器无法直连，音频只能过服务器中转而白烧带宽
    "KuwoMusicClient": {
        "label": "酷我音乐", "short": "酷我", "color": "#ffb400",
        "playlist": True, "default": False, "enabled": False,
        "offline_reason": "音源不支持直连下载，已下线",
    },
    # 已下线：同上
    "MiguMusicClient": {
        "label": "咪咕音乐", "short": "咪咕", "color": "#ff5a5f",
        "playlist": True, "default": False, "enabled": False,
        "offline_reason": "音源不支持直连下载，已下线",
    },
    "QianqianMusicClient": {
        "label": "千千音乐", "short": "千千", "color": "#6c5ce7",
        "playlist": True, "default": False, "enabled": False,
        "offline_reason": "已无可用音源，已下线",
    },
    # 已下线：只返回 m4a，要交付 mp3 必须服务端转码；且搜到的多为翻唱
    "SodaMusicClient": {
        "label": "汽水音乐", "short": "汽水", "color": "#00d4aa",
        "playlist": False, "default": False, "enabled": False,
        "offline_reason": "只提供 m4a，需服务端转码，且音源多为翻唱，已下线",
    },
    # 已下线：直链全部落在 *.kuwo.cn（酷我马甲站），同样没有 CORS
    "BodianMusicClient": {
        "label": "波点音乐", "short": "波点", "color": "#ff7ac6",
        "playlist": False, "default": False, "enabled": False,
        "offline_reason": "直链走酷我 CDN，不支持浏览器直连，已下线",
    },
}


def is_enabled(source: str) -> bool:
    meta = PLATFORMS.get(source)
    return bool(meta) and meta.get("enabled", True)


# 实际在用的平台（对外所有入口都以此为准）
ENABLED_SOURCES = [k for k, v in PLATFORMS.items() if v.get("enabled", True)]
DEFAULT_SOURCES = [k for k, v in PLATFORMS.items() if v.get("enabled", True) and v["default"]]

SEARCH_POOL = BoundedPool(Config.SEARCH_WORKERS, "mp3search")
QQ_SEARCH_POOL = BoundedPool(Config.QQ_SEARCH_WORKERS, "mp3qq")
_SEARCH_SLOTS = threading.BoundedSemaphore(Config.SEARCH_WORKERS)


def normalize_sources(sources):
    if not sources:
        return list(DEFAULT_SOURCES)
    out = []
    for s in sources:
        s = str(s).strip()
        if s in PLATFORMS and is_enabled(s) and s not in out:
            out.append(s)
    return out or list(DEFAULT_SOURCES)


def get_client(source: str):
    """每个任务独立使用客户端，避免复用工作线程时串用上次请求的会话。"""
    return BuildMusicClient(module_cfg={
        "type": source,
        "search_size_per_source": Config.SEARCH_SIZE_PER_SOURCE,
        "disable_print": True,
        "max_retries": 2,
        "maintain_session": True,
        "work_dir": str(Config.MUSICDL_WORK_DIR),
    })


@contextmanager
def client_session(source):
    client = get_client(source)
    try:
        yield client
    finally:
        for owner in (client, getattr(client, "audio_link_tester", None),
                      getattr(client, "quark_audio_link_tester", None)):
            session = getattr(owner, "session", None)
            if session is not None:
                session.close()


def needs_transcode(source: str) -> bool:
    """该平台的音源是否必须经服务端转码（无法浏览器直连交付 mp3）。"""
    return bool((PLATFORMS.get(source) or {}).get("transcode"))


def source_note(source: str) -> str:
    """平台说明（悬浮提示 / 选中 toast 用），文案跟着价目表走。"""
    meta = PLATFORMS.get(source) or {}
    if meta.get("note"):
        return meta["note"]
    if needs_transcode(source):
        return f"需服务端转码，{Config.PRICE_CREDIT_TRANSCODE} 积分/首"
    return ""


def source_timeout(source: str) -> int:
    """单平台搜索超时：需要服务端转码/走第三方接口的平台给更长预算，否则用户主动勾选也拿不到结果。"""
    meta = PLATFORMS.get(source) or {}
    try:
        return int(meta.get("timeout") or Config.SOURCE_TIMEOUT)
    except (TypeError, ValueError):
        return Config.SOURCE_TIMEOUT


def meta_payload(source: str) -> dict:
    meta = PLATFORMS.get(source) or {}
    transcode = needs_transcode(source)
    price = pricing.unit_price("mp3", transcode)
    return {
        "key": source,
        "label": meta.get("label", source),
        "short": meta.get("short", source),
        "color": meta.get("color", "#888"),
        "playlist": bool(meta.get("playlist")),
        "default": bool(meta.get("default")),
        "transcode": transcode,
        "credits": price["credits"],
        "free_ok": price["free_ok"],
        "note": source_note(source),
    }


# ---------- 曲目会话缓存（搜索结果里的直链不暴露给前端） ----------
@dataclass(slots=True, frozen=True, repr=False)
class CachedTrack:
    """仅保存交付和重建歌单条目需要的数据，不保留音源原始响应。"""
    identifier: str | None
    song_name: str
    singers: str | None
    album: str | None
    ext: str | None
    file_size: str | None
    file_size_bytes: int | None
    duration: str | None
    duration_s: int | None
    cover_url: str | None
    lyric: str | None
    download_url: str | None
    default_download_headers: dict | None
    default_download_cookies: dict | None

    @classmethod
    def from_song(cls, song):
        # 只取白名单字段，独立复制可变的请求参数。
        data = {name: getattr(song, name, None) for name in cls.__slots__}
        for name in ("default_download_headers", "default_download_cookies"):
            data[name] = dict(data[name]) if data[name] else None
        return cls(**data)


class TrackStore:
    def __init__(self, ttl=1800, cap=Config.TRACK_CACHE_CAP):
        self._data = OrderedDict()
        self._lock = threading.Lock()
        self.ttl = ttl
        self.cap = cap

    def put(self, song_info, platform):
        key = self._key(platform, song_info)
        track = CachedTrack.from_song(song_info)
        with self._lock:
            self._data[key] = (time.monotonic(), track, platform)
            self._data.move_to_end(key)
            if len(self._data) > self.cap:
                self._data.popitem(last=False)
        return key

    def get(self, key):
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            ts, song, platform = item
            if time.monotonic() - ts >= self.ttl:
                self._data.pop(key, None)
                return None
            return song, platform

    def current(self, tracks, stamp):
        """底层条目已淘汰、过期或被其他音质覆盖时，短缓存也失效。"""
        with self._lock:
            cutoff = time.monotonic() - self.ttl
            for track in tracks:
                entry = self._data.get(track["track_key"])
                if not entry or not cutoff < entry[0] <= stamp:
                    return False
                # 逐首推送期间，同一曲目可能已被另一个音质的检索替换。
                if (entry[1].ext or "").lstrip(".").lower() != track["ext"]:
                    return False
            return True

    def prune(self):
        # 按写入时间排序，首条仍有效时其余条目也有效。
        with self._lock:
            cutoff = time.monotonic() - self.ttl
            while self._data and next(iter(self._data.values()))[0] <= cutoff:
                self._data.popitem(last=False)

    @staticmethod
    def _key(platform, song):
        ident = getattr(song, "identifier", "") or getattr(song, "song_name", "")
        return f"{platform}:{ident}"


TRACKS = TrackStore()


def track_payload(song, platform):
    transcode = needs_transcode(platform)
    mp3_price = pricing.unit_price("mp3", transcode)
    flac_price = pricing.unit_price("flac", transcode)
    return {
        "track_key": TrackStore._key(platform, song),
        "platform": platform,
        "platform_label": PLATFORMS.get(platform, {}).get("label", platform),
        "platform_color": PLATFORMS.get(platform, {}).get("color", "#888"),
        "song_name": song.song_name or "",
        "singers": song.singers or "",
        "album": song.album or "",
        "ext": (song.ext or "").lstrip(".").lower(),
        "file_size": song.file_size or "",
        "file_size_bytes": song.file_size_bytes or 0,
        "duration": song.duration or "",
        "duration_s": song.duration_s or 0,
        "cover_url": usable_cover(song.cover_url or ""),
        "has_lyric": bool(song.lyric),
        "transcode": transcode,
        "price": {
            "mp3": {"credits": mp3_price["credits"], "free_ok": mp3_price["free_ok"]},
            "flac": {"credits": flac_price["credits"], "free_ok": flac_price["free_ok"]},
        },
    }


def _request_overrides(source, profile="mp3"):
    """MP3 档才强制走「音质列表」分支。

    网易云在无 cookies 时会直接吃第三方接口返回的无损文件（单首 130MB+），
    传一个与内置默认值不同的 cookie 即可让它按音质档位申请 320k MP3。
    但内置 cookie 没有无损权益，所以无损档反而要放开走第三方无损通道。
    酷狗/QQ 传 cookies 会砍掉大半搜索结果，一律不动。
    """
    if source == "NeteaseMusicClient" and profile == "mp3":
        try:
            from musicdl.modules.utils.neteaseutils import DEFAULT_COOKIES
            cookies = dict(DEFAULT_COOKIES)
        except Exception:
            cookies = {}
        cookies["MP3DL"] = "1"
        return {"cookies": cookies}
    return {}


LOSSLESS_EXTS = {"flac", "wav", "ape", "alac", "wv", "tta", "dsf", "dff"}


def _sort_result(result, profile):
    if profile == "mp3":
        return dict(result, tracks=sorted(result["tracks"], key=lambda t: t["ext"] in LOSSLESS_EXTS))
    return result


def search_one(source: str, keyword: str, profile: str = "mp3"):
    return _sort_result(search_stream(source, keyword, profile), profile)


class _HookList(list):
    """带钩子的 list：musicdl 的 _search 每解析出一首就 append 一次，
    把它的目标容器换成这个类，就能在搜索过程中拿到单曲，实现边搜边推。
    """

    def __init__(self, on_append):
        super().__init__()
        self._on_append = on_append

    def append(self, item):
        super().append(item)
        try:
            self._on_append(item)
        except Exception:  # 回调失败不能影响搜索本身
            pass

    def extend(self, items):
        for item in items:
            self.append(item)


@usesearchheaderscookies
def _search_pages(client, keyword, overrides, emit):
    # 复用上游的请求构造及逐页解析，在当前音源线程执行，避免再创建线程池、
    # 终端进度刷新线程以及将完整的原始响应序列化到诊断文件。
    urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides=overrides)
    progress = Progress(disable=True)
    for url in urls:
        client._search(keyword, url, overrides, _HookList(emit), progress)


def search_stream(source: str, keyword: str, profile: str = "mp3", on_track=None):
    """逐首推送，普通搜索和流式搜索使用同一套解析和去重逻辑。"""
    started = time.monotonic()
    hits, seen = [], set()

    def emit(song):
        key = TrackStore._key(source, song)
        if not song.song_name or key in seen:
            return
        seen.add(key)
        TRACKS.put(song, source)
        payload = track_payload(song, source)
        hits.append(payload)
        if on_track is not None:
            on_track(payload)

    with quality.use_profile(source, profile), client_session(source) as client:
        _search_pages(client, keyword, _request_overrides(source, profile), emit)
    return {
        "platform": source,
        "label": PLATFORMS.get(source, {}).get("label", source),
        "count": len(hits),
        "elapsed": round(time.monotonic() - started, 2),
        "tracks": hits,
    }


def search_error(source, message):
    return {"platform": source, "label": PLATFORMS[source]["label"],
            "count": 0, "elapsed": 0, "tracks": [], "error": message}


def _submit_search(source, fn, *args, deadline=None):
    # QQ 排队时不占用普通音源的线程，两个池执行检索时共享全局额度。
    pool = QQ_SEARCH_POOL if source == "QQMusicClient" else SEARCH_POOL

    def run():
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        if not _SEARCH_SLOTS.acquire(timeout=remaining):
            raise TimeoutError
        try:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
            return fn(*args)
        finally:
            _SEARCH_SLOTS.release()

    wait = 0 if deadline is None else max(0, deadline - time.monotonic())
    return pool.submit(run, wait=wait)


def _make_search_broker():
    return SearchBroker(
        Config.SEARCH_CACHE_SECONDS, Config.SEARCH_CACHE_CAP, _submit_search,
        lambda *args: search_stream(*args), search_error,
        lambda tracks, stamp: TRACKS.current(tracks, stamp),
    )


SEARCHES = _make_search_broker()


def search_all(keyword, sources, profile="mp3", *, fresh=False):
    """和流式搜索共享音源任务，普通接口在副本中按原规则排列音质。"""
    sources = normalize_sources(sources)
    deadline = time.monotonic() + max(source_timeout(s) for s in sources)
    done = {}
    with SEARCHES.subscribe(keyword, sources, profile, fresh=fresh) as events:
        while len(done) < len(sources):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                kind, src, payload = events.get(timeout=remaining)
            except queue.Empty:
                break
            if kind == "platform":
                done[src] = _sort_result(payload, profile)
    return [done[src] if src in done else search_error(src, "timeout") for src in sources]


def search_specific(source, keyword, profile="mp3"):
    """针对某个平台重新检索（用于无损档或链接失效后的补救）。"""
    if not is_enabled(source):
        raise RuntimeError("该音源已下线")
    # 已付费任务允许等待队列空位，排队时间计入本次音源预算。
    timeout = source_timeout(source)
    deadline = time.monotonic() + timeout
    # 换源时原链接可能已经失效，直接重新解析，避免复用刚失败的结果。
    future = _submit_search(source, search_one, source, keyword, profile, deadline=deadline)
    try:
        return future.result(timeout=max(0, deadline - time.monotonic()))
    finally:
        future.cancel()
