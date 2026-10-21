#!/usr/bin/env bash

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

LOG_ROOT="$BASE_DIR/logs"
PLOTTER="$BASE_DIR/graph/pcap_log_plot.py"

echo "========================================"
echo "[INFO] PCAP RTT plot batch"
echo "[INFO] Log root: $LOG_ROOT"
echo "========================================"

for dir in "$LOG_ROOT"/*1019*; do
    [[ -d "$dir" ]] || continue

    RTT_LOG="$dir/pcap_delivery_delay.log"
    RTT_PLOT="$dir/pcap_rtt.png"
    RTT_SUMMARY="$dir/pcap_rtt_summary.txt"

    # Delivery delay log가 없으면 건너뜀
    if [[ ! -s "$RTT_LOG" ]]; then
        echo "[SKIP] No delivery delay log: $dir"
        continue
    fi

    if [[ -s "$RTT_PLOT" && -s "$RTT_SUMMARY" ]]; then
        echo "[SKIP] Plot and summary already exist: $dir"
        continue
    fi

    echo
    echo "========================================"
    echo "[INFO] Processing:"
    echo "  $dir"
    echo "[INFO] RTT log:"
    echo "  $RTT_LOG"
    echo "========================================"

    #
    # 서버 부하를 줄이기 위해 낮은 CPU/I/O 우선순위 사용
    #
    nice -n 15 \
        ionice -c2 -n7 \
        python3 "$PLOTTER" "$dir"

    RET=$?

    if [[ $RET -eq 0 ]]; then
        echo "[INFO] Plot completed"

        [[ -s "$RTT_PLOT" ]] && \
            echo "[INFO] Plot    : $RTT_PLOT"

        [[ -s "$RTT_SUMMARY" ]] && \
            echo "[INFO] Summary : $RTT_SUMMARY"
    else
        echo "[ERROR] Plot failed: $dir"
    fi

    #
    # 특히 BBR 대용량 로그 처리 후 잠시 대기
    #
    sleep 3
done

echo
echo "========================================"
echo "[INFO] All RTT plots finished."
echo "========================================"