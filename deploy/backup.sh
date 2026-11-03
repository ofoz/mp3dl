#!/usr/bin/env bash
# 备份 mp3dl 数据库（SQLite 在线备份，WAL 下也一致）
#
# 用法：
#   ./deploy/backup.sh                 # 备份到 storage/backups/db-<时间戳>.db
#   ./deploy/backup.sh /data/bak       # 备份到指定目录
#   KEEP_DAYS=30 ./deploy/backup.sh    # 保留 30 天（默认 14）
#
# 为什么不用 cp：数据库开的是 WAL 模式，直接 cp 主库文件会漏掉 -wal 里
# 尚未合并的事务，恢复时可能少一批数据。sqlite3 的 backup() 会保证一致。
set -euo pipefail

CONTAINER="${MP3DL_CONTAINER:-mp3dl}"
KEEP_DAYS="${KEEP_DAYS:-14}"
STAMP="$(date +%Y%m%d-%H%M%S)"
NAME="db-$STAMP.db"

cd "$(dirname "$0")/.."                       # 总是从项目根目录执行
DEST_DIR="${1:-storage/backups}"
mkdir -p "$DEST_DIR"

if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" >/dev/null 2>&1; then
    echo "容器 $CONTAINER 不存在或未运行，先 docker compose up -d" >&2
    exit 1
fi

# 容器内做备份（同一个文件系统内，避开宿主权限与 WAL 一致性问题）
# 路径按 app/config.py 的规则推导，MP3DL_STORAGE / MP3DL_DB 改过也能对上
docker exec "$CONTAINER" python -c "
import os, pathlib, sqlite3
storage = pathlib.Path(os.environ.get('MP3DL_STORAGE') or '/app/mp3dl/storage')
db = pathlib.Path(os.environ.get('MP3DL_DB') or (storage / 'mp3dl.db'))
bak = storage / 'backups' / '$NAME'
bak.parent.mkdir(parents=True, exist_ok=True)
src = sqlite3.connect(str(db), timeout=30)
dst = sqlite3.connect(str(bak))
src.backup(dst)
dst.close(); src.close()
print('backup ok:', bak, bak.stat().st_size, 'bytes')
"

# 如果目标不是默认的 storage/backups，再搬一份出去
if [ "$DEST_DIR" != "storage/backups" ]; then
    cp "storage/backups/$NAME" "$DEST_DIR/$NAME"
fi

echo "已备份 -> $DEST_DIR/$NAME  ($(du -h "$DEST_DIR/$NAME" | cut -f1))"

# 只清理本脚本自己的备份文件，不碰别的
find "$DEST_DIR" -maxdepth 1 -name 'db-*.db' -type f -mtime "+$KEEP_DAYS" -print -delete \
    | sed 's/^/已清理过期备份: /'

echo "恢复方法："
echo "  docker compose stop mp3dl"
echo "  mv storage/mp3dl.db storage/mp3dl.db.bad"
echo "  cp $DEST_DIR/$NAME storage/mp3dl.db"
echo "  chown 1000:1000 storage/mp3dl.db"
echo "  docker compose up -d"
