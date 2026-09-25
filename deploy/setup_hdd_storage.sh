#!/usr/bin/env bash
# TestDataFarm の生成ファイル領域を HDD 上に用意する(個人サーバー 用)。
#
# 使い方:  sudo deploy/setup_hdd_storage.sh /mnt/hdd/testdatafarm
#
# このスクリプトはディスクのフォーマットやマウント設定の変更を行わない。
# HDD は事前に /etc/fstab でマウントしておくこと(README「HDDの準備」参照)。
set -euo pipefail

DIR="${1:?保存先ディレクトリを指定してください(例: /mnt/hdd/testdatafarm)}"
APP_UID=1000  # Dockerfile の app ユーザー
MARKER=".testdatafarm-storage"

if [ "$(id -u)" -ne 0 ]; then
  echo "root で実行してください(sudo)。" >&2
  exit 1
fi

PARENT="$(dirname "$DIR")"
if [ ! -d "$PARENT" ]; then
  echo "親ディレクトリ $PARENT がありません。HDD のマウントポイントを確認してください。" >&2
  exit 1
fi

# 親ディレクトリがルートファイルシステム(SSD)上なら中止する
MOUNT_TARGET="$(findmnt -n -o TARGET --target "$PARENT")"
MOUNT_SOURCE="$(findmnt -n -o SOURCE --target "$PARENT")"
if [ "$MOUNT_TARGET" = "/" ]; then
  echo "$PARENT はルートファイルシステム($MOUNT_SOURCE)上にあります。HDD がマウントされていないようです。中止します。" >&2
  exit 1
fi

mkdir -p "$DIR/files" "$DIR/work"
if [ ! -f "$DIR/$MARKER" ]; then
  {
    echo "TestDataFarm storage marker"
    echo "created_at=$(date -Iseconds)"
    echo "device=$MOUNT_SOURCE mount=$MOUNT_TARGET"
  } > "$DIR/$MARKER"
fi
chown -R "$APP_UID:$APP_UID" "$DIR"
chmod 755 "$DIR"  # nginx コンテナ(別ユーザー)が完成ファイルを読めるようにする

echo "準備完了: $DIR"
echo "  デバイス : $MOUNT_SOURCE ($MOUNT_TARGET にマウント)"
echo "  空き容量 : $(df -h --output=avail "$DIR" | tail -1 | tr -d ' ')"
echo ".env に LOGSVC_HOST_DATA_DIR=$DIR を設定してください。"
