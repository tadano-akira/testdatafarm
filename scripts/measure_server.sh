#!/usr/bin/env bash
# 個人サーバー での稼働検証(仕様書第15.2節)。
# 本番と同じイメージ・同じ優先度(nice 10)で scripts/benchmark.py を実行し、
# その間のサーバー全体の状態を5秒間隔で記録する。
#
# 使い方(~/testdatafarm で実行):
#   scripts/measure_server.sh <ラベル> [benchmark.py の引数...]
#   例: scripts/measure_server.sh uniform
#       scripts/measure_server.sh peak --pattern peak
#       scripts/measure_server.sh longurl --long-url
#
# 結果: /mnt/hdd/testdatafarm/bench/<日時>_<ラベル>/ に result.txt, monitor.csv, summary.txt
set -euo pipefail

LABEL="${1:?ラベルを指定してください}"
shift
HOST_DATA_DIR="$(grep -E '^LOGSVC_HOST_DATA_DIR=' .env | cut -d= -f2-)"
DISK="${MEASURE_DISK:-sda}"                       # 生成ファイルを書くディスク(HDD)
PUBLIC_URL="${MEASURE_URL:-https://farm.mopeo.org/accounts/login/}"
INTERVAL=5
RUN_ID="$(date +%Y%m%d_%H%M%S)_${LABEL}"
OUT="${HOST_DATA_DIR}/bench/${RUN_ID}"
CONTAINER="tdf-bench-${LABEL}"
mkdir -p "$OUT"

cpu_snapshot() { awk '/^cpu /{idle=$5+$6; total=0; for(i=2;i<=NF;i++) total+=$i; print total, idle}' /proc/stat; }
disk_snapshot() { awk -v d="$DISK" '$3==d{print $6, $10}' /proc/diskstats; }  # 読み取り・書き込みセクタ数

monitor() {
  # 監視は計測の補助なので、1回の取得失敗で止めない(read は改行なしの出力で非0を返す)
  set +e +o pipefail
  echo "time,elapsed_s,cpu_busy_pct,load1,mem_available_mb,swap_used_mb,disk_read_mb_s,disk_write_mb_s,bench_mem_mb,public_latency_ms,public_status" > "$OUT/monitor.csv"
  local start; start=$(date +%s)
  read -r ct0 ci0 < <(cpu_snapshot)
  read -r dr0 dw0 < <(disk_snapshot)
  while true; do
    sleep "$INTERVAL"
    read -r ct1 ci1 < <(cpu_snapshot)
    read -r dr1 dw1 < <(disk_snapshot)
    local busy load mem swap rd wr bmem lat code
    busy=$(awk -v t=$((ct1-ct0)) -v i=$((ci1-ci0)) 'BEGIN{printf "%.1f", (t>0 ? (t-i)*100/t : 0)}')
    rd=$(awk -v s=$((dr1-dr0)) -v n=$INTERVAL 'BEGIN{printf "%.1f", s*512/1048576/n}')
    wr=$(awk -v s=$((dw1-dw0)) -v n=$INTERVAL 'BEGIN{printf "%.1f", s*512/1048576/n}')
    load=$(cut -d' ' -f1 /proc/loadavg)
    mem=$(awk '/MemAvailable/{printf "%d", $2/1024}' /proc/meminfo)
    swap=$(awk '/SwapTotal/{t=$2} /SwapFree/{f=$2} END{printf "%d", (t-f)/1024}' /proc/meminfo)
    bmem=$(docker stats --no-stream --format '{{.MemUsage}}' "$CONTAINER" 2>/dev/null \
      | awk '{v=$1; u=v; gsub(/[0-9.]/,"",u); gsub(/[A-Za-z]/,"",v); m=(u=="GiB")?v*1024:(u=="KiB")?v/1024:v; printf "%d", m}')
    read -r code lat < <(curl -s -o /dev/null -m 20 -w '%{http_code} %{time_total}' "$PUBLIC_URL" || echo "000 0")
    lat=$(awk -v s="$lat" 'BEGIN{printf "%d", s*1000}')
    echo "$(date +%H:%M:%S),$(( $(date +%s) - start )),$busy,$load,$mem,$swap,$rd,$wr,${bmem:-0},$lat,$code" >> "$OUT/monitor.csv"
    ct0=$ct1; ci0=$ci1; dr0=$dr1; dw0=$dw1
  done
}

{
  echo "run_id: $RUN_ID"
  echo "args: $*"
  echo "git: $(git log --oneline -1)"
  echo "disk free before: $(df -h --output=avail "$HOST_DATA_DIR" | tail -1 | tr -d ' ')"
} > "$OUT/summary.txt"

monitor &
MON_PID=$!
trap 'kill $MON_PID 2>/dev/null || true' EXIT

set +e
docker compose run --rm --no-deps -T --name "$CONTAINER" worker \
  nice -n 10 python scripts/benchmark.py --out "/data/bench/${RUN_ID}/work" "$@" > "$OUT/result.txt" 2>&1
RC=$?
set -e
kill $MON_PID 2>/dev/null || true
wait $MON_PID 2>/dev/null || true

{
  echo "exit code: $RC"
  echo "--- benchmark ---"
  cat "$OUT/result.txt"
  echo "--- server during run (max / avg) ---"
  awk -F, 'NR>1{n++; for(i=3;i<=10;i++){s[i]+=$i; if($i>m[i]||n==1)m[i]=$i}; if($11!="200")bad++}
    END{if(n==0){print "監視データなし(5秒未満で終了)"; exit}
        split("cpu_busy_pct load1 mem_available_mb swap_used_mb disk_read_mb_s disk_write_mb_s bench_mem_mb public_latency_ms",h," ");
        for(i=3;i<=10;i++) printf "%-18s max %8.1f  avg %8.1f\n", h[i-2], m[i], s[i]/n;
        printf "mem_available_mb の最小値は monitor.csv を参照\npublic non-200 responses: %d / %d\n", bad+0, n}' "$OUT/monitor.csv"
  echo "min mem_available_mb: $(awk -F, 'NR>1{if(min==""||$5<min)min=$5} END{print min}' "$OUT/monitor.csv")"
  echo "disk free after: $(df -h --output=avail "$HOST_DATA_DIR" | tail -1 | tr -d ' ')"
} >> "$OUT/summary.txt"
rmdir "$OUT/work" 2>/dev/null || true
cat "$OUT/summary.txt"
