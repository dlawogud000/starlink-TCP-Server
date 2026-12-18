#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

LOG_ROOT="$BASE_DIR/logs"
PARSER="$BASE_DIR/graph/pcap_to_log.py"

for dir in "$LOG_ROOT"/*auto*; do
    # 매칭되는 디렉터리가 없을 경우
    [[ -d "$dir" ]] || continue

    PCAP="$dir/server_tcpdump.pcap"

    if [[ ! -s "$PCAP" ]]; then
        echo "[WARN] PCAP missing or empty: $PCAP"
        continue
    fi

    RTT_LOG="$dir/pcap_delivery_delay.log"

    if [[ -s "$RTT_LOG" ]]; then
        echo "[SKIP] Already processed: $dir"
        continue
    fi

    echo
    echo "========================================"
    echo "[INFO] Processing:"
    echo "  $dir"
    echo "========================================"

    nice -n 15 \
        ionice -c2 -n7 \
        python3 "$PARSER" \
            "$PCAP" \
            --ports 20075 20076

    RET=$?

    if [[ $RET -eq 0 ]]; then
        echo "[INFO] Done: $dir"
    else
        echo "[ERROR] Failed: $dir"
        continue
    fi

    # 서버 부하를 조금 낮추기 위해 다음 파일 전 대기
    sleep 3

   
    # nice -n 15 \
    #     ionice -c2 -n7 \
    #     python3 \
    #         "$BASE_DIR/graph/pcap_log_plot.py" \
    #         "$dir"

    # sleep 3
done

echo
echo "[INFO] All PCAP processing finished."