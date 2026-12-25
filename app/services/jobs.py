"""下载任务队列：单曲 / 歌单批量，进度落库，ZIP 打包"""
import logging
import os
import re
import unicodedata
import uuid
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

from ..config import Config
from .. import db
from . import pipeline, platforms, pricing


log = logging.getLogger(__name__)
EXECUTOR = ThreadPoolExecutor(max_workers=Config.JOB_WORKERS, thread_name_prefix="mp3job")
_counters = {}
_lock = threading.Lock()


def create_job(kind, tracks, quality, user_id, ip, title=""):
    tracks = tracks[: Config.MAX_PLAYLIST_TRACKS]
    job_id = uuid.uuid4().hex
    db.create_job(job_id, kind, user_id, ip, quality, title, len(tracks))
    for i, track in enumerate(tracks):
        db.add_job_item(job_id, i, track, quality)
    return job_id


def start(job_id):
    items = db.get_job_items(job_id)
    if not items:
        db.update_job(job_id, status="failed")
        return
    db.update_job(job_id, status="running")
    with _lock:
        _counters[job_id] = {"remaining": len(items)}
    for item in items:
        EXECUTOR.submit(_run_item, job_id, item["id"])


def _run_item(job_id, item_id):
    job = db.get_job(job_id)
    if not job or job["status"] == "cancelled":
        _finish_one(job_id)
        return
    item = db.one("SELECT * FROM job_items WHERE id=?", (item_id,))
    if not item:
        _finish_one(job_id)
        return
    ref = f"{job_id}:{item['idx']}"
    try:
        error = _try_sources(item, ref, job["ip"])
    except Exception:
        log.exception("任务 %s 处理异常", ref)
        error = "任务处理异常，请稍后重试"
    try:
        if error:
            with db.transaction():
                refunded = pricing.refund_ref(ref, "下载未完成，已退回")
                if refunded and Config.BILLING_ENABLED:
                    error += "，积分或免费额度已退回"
                db.update_item(item_id, status="failed", error=error)
                db.bump_job(job_id, "failed")
    finally:
        _finish_one(job_id)


def _normalize(text):
    return "".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def _matches(item, song):
    # 保留版本标记，避免把原唱换成同名翻唱、伴奏或现场版。
    if not item["song_name"] or _normalize(item["song_name"]) != _normalize(song.song_name):
        return False

    def artists(names):
        return {_normalize(name) for name in re.split(r"[,，、/;；&]+", names or "") if name.strip()}

    return bool(item["singers"]) and artists(item["singers"]) == artists(song.singers)


def _candidate_songs(item):
    """先用原记录，失效后每个平台按目标音质检索一次。普通平台优先于转码平台。"""
    original = item["platform"]
    quality = item["quality"]
    seen = set()

    def usable(hit, source, key):
        if not hit or hit[1] != source:
            return False
        song = hit[0]
        url = getattr(song, "download_url", None)
        if not url or (quality == "flac" and not pipeline.transcode.is_lossless(song.ext)):
            return False
        if key != item["track_key"] and not _matches(item, song):
            return False
        identity = (source, key, url)
        if identity in seen:
            return False
        seen.add(identity)
        return True

    keyword = f"{item['song_name']} {item['singers']}".strip()
    sources = [original, *sorted(platforms.ENABLED_SOURCES, key=platforms.needs_transcode)]
    for source in dict.fromkeys(sources):
        if not platforms.is_enabled(source):
            continue
        if source == original and item["track_key"]:
            hit = platforms.TRACKS.get(item["track_key"])
            if usable(hit, source, item["track_key"]):
                yield hit[0], source
        try:
            result = platforms.search_specific(source, keyword, profile=quality)
        except Exception as err:
            log.warning("音源 %s 检索异常 %s", source, type(err).__name__)
            continue
        for candidate in result.get("tracks") or []:
            key = candidate.get("track_key")
            hit = platforms.TRACKS.get(key)
            if usable(hit, source, key):
                yield hit[0], source


def _try_sources(item, ref, ip):
    """只在文件就绪并结算成功后发布结果。失败原因不含上游地址或异常详情。"""
    item_id = item["id"]

    def progress(status):
        db.update_item(item_id, status=status)

    progress("resolving")
    insufficient = None
    for song, source in _candidate_songs(item):
        try:
            row = pipeline.ensure_file(song, source, item["quality"], on_status=progress)
        except Exception as err:
            log.warning("任务 %s 音源 %s 下载异常 %s", ref, source, type(err).__name__)
            progress("resolving")
            continue
        try:
            with db.transaction():
                charge_id = pricing.commit_ref(ref, source, platforms.needs_transcode(source))
                name = row.get("song_name") or item["song_name"]
                singers = row.get("singers") or item["singers"]
                db.log_download(charge_id, ip, name, singers, row.get("size") or 0)
                db.update_item(item_id, status="done", file_id=row["token"], source_used=source,
                               song_name=name, singers=singers)
                db.bump_job(item["job_id"], "finished")
            return None
        except pricing.InsufficientCredits as err:
            insufficient = err
            progress("resolving")
    if insufficient:
        return f"备用音源积分不足，还差 {insufficient.short} 积分"
    if item["quality"] == "flac":
        return "所有音源均未能提供可用的无损版本"
    return "所有音源均下载失败"


def _finish_one(job_id):
    with _lock:
        state = _counters.get(job_id)
        if not state:
            return
        state["remaining"] -= 1
        finished = state["remaining"] <= 0
        if finished:
            _counters.pop(job_id, None)
    if not finished:
        return
    job = db.get_job(job_id)
    if not job:
        return
    total, failed = job["total"], job["failed"]
    status = "done" if failed == 0 else ("failed" if failed >= total else "partial")
    db.update_job(job_id, status=status, finished=total - failed)


def job_detail(job_id):
    job = db.get_job(job_id)
    if not job:
        return None
    items = db.get_job_items(job_id)
    refunded = 0
    if job["failed"]:
        refunded = db.one(
            """SELECT COUNT(*) AS n FROM charges c JOIN job_items i ON c.ref=i.job_id || ':' || i.idx
               WHERE i.job_id=? AND i.status='failed' AND c.status='refunded' AND c.amount>0""",
            (job_id,),
        )["n"]
    return {
        "refunded": refunded,
        "id": job["id"],
        "kind": job["kind"],
        "title": job["title"],
        "quality": job["quality"],
        "status": job["status"],
        "total": job["total"],
        "finished": job["finished"],
        "failed": job["failed"],
        "created_at": job["created_at"],
        "items": [
            {
                "idx": it["idx"],
                "song_name": it["song_name"],
                "singers": it["singers"],
                "album": it["album"],
                "cover_url": it["cover_url"],
                "status": it["status"],
                "error": it["error"],
                "file_id": it["file_id"],
                "platform": it["platform"],
                "source_used": it["source_used"],
            }
            for it in items
        ],
    }


def build_zip(job_id, dst_path):
    job = db.get_job(job_id)
    if not job:
        raise FileNotFoundError("任务不存在")
    rows = db.query(
        """SELECT f.*, i.song_name AS i_name, i.singers AS i_singers
           FROM job_items i JOIN files f ON f.token = i.file_id
           WHERE i.job_id=? ORDER BY i.idx ASC""",
        (job_id,),
    )
    if not rows:
        raise FileNotFoundError("没有可打包的文件")
    used = set()
    with zipfile.ZipFile(dst_path, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for row in rows:
            if not os.path.exists(row["path"]):
                continue
            name = _safe_name(f"{row['song_name']} - {row['singers']}") + f".{row['ext']}"
            base, i = name, 1
            while name in used:
                stem, ext = os.path.splitext(base)
                name = f"{stem} ({i}){ext}"
                i += 1
            used.add(name)
            zf.write(row["path"], arcname=name)
    return dst_path


def _safe_name(name):
    for ch in '<>:"/\\|?*\n\r\t':
        name = name.replace(ch, "_")
    return (name or "track").strip()[:120]
