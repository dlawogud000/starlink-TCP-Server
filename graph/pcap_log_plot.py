#!/usr/bin/env python3

import argparse
import re
from collections import defaultdict
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import matplotlib.ticker as ticker


RTT_PATTERN = re.compile(
    r"^(?P<time>\d+(?:\.\d+)?)"
    r".*?\bdelay_ms=(?P<rtt>\d+(?:\.\d+)?)"
    r".*?\bflow=(?P<flow>\d+)"
)


def read_rtt_log(
    path,
    allowed_ports,
    sample_every=1,
):
    data = defaultdict(list)
    counters = defaultdict(int)

    with path.open(
        "r",
        encoding="utf-8",
        errors="replace",
    ) as f:

        for line in f:
            line = line.strip()

            if not line:
                continue

            m = RTT_PATTERN.search(line)

            if not m:
                continue

            timestamp = float(
                m.group("time")
            )

            rtt_ms = float(
                m.group("rtt")
            )

            flow = int(
                m.group("flow")
            )

            if flow not in allowed_ports:
                continue

            counters[flow] += 1

            # 그림용 sample만 RAM에 보관
            if counters[flow] % sample_every != 0:
                continue

            data[flow].append(
                (timestamp, rtt_ms)
            )

    return data

def read_rtt_values(path, allowed_ports):
    values = defaultdict(list)

    with path.open(
        "r",
        encoding="utf-8",
        errors="replace",
    ) as f:

        for line in f:
            m = RTT_PATTERN.search(line)

            if not m:
                continue

            flow = int(m.group("flow"))

            if flow not in allowed_ports:
                continue

            rtt = float(m.group("rtt"))

            values[flow].append(rtt)

    return values

# def read_retrans_log(path, allowed_ports):
#     """
#     Expected format:

#     1787128962.084112167
#     frame=59492
#     flow=20075
#     type=fast
#     src=...
#     dst=...
#     seq=...
#     """

#     data = defaultdict(list)

#     with path.open(
#         "r",
#         encoding="utf-8",
#         errors="replace",
#     ) as f:
#         for line in f:
#             line = line.strip()

#             if not line:
#                 continue

#             m = RETRANS_PATTERN.search(line)

#             if not m:
#                 continue

#             timestamp = float(m.group("time"))
#             flow = int(m.group("flow"))
#             retrans_type = m.group("type")

#             if flow not in allowed_ports:
#                 continue

#             data[flow].append(
#                 (timestamp, retrans_type)
#             )

#     for flow in data:
#         data[flow].sort(
#             key=lambda x: x[0]
#         )

#     return data


def find_global_start(
    rtt_data,
):
    timestamps = []

    for samples in rtt_data.values():
        timestamps.extend(
            timestamp
            for timestamp, _ in samples
        )

    if not timestamps:
        return None

    return min(timestamps)


def plot_rtt(
    rtt_data,
    ports,
    output_path,
    start_time,
    absolute_time=False,
    rtt_ylim=None,
):
    MAX_PLOT_POINTS = 100_000

    plt.figure(figsize=(12, 5))

    plotted = False

    for flow in ports:
        samples = rtt_data.get(flow, [])

        if not samples:
            print(
                f"[WARN] No RTT samples "
                f"for flow {flow}"
            )
            continue

        timestamps = np.array(
            [x[0] for x in samples]
        )

        rtts = np.array(
            [x[1] for x in samples]
        )

        if len(timestamps) > MAX_PLOT_POINTS:
            step = int(
                np.ceil(
                    len(timestamps) /
                    MAX_PLOT_POINTS
                )
            )

            print(
                f"[INFO] Flow {flow}: "
                f"downsampling plot "
                f"{len(timestamps)} -> "
                f"{len(timestamps[::step])}"
            )

        if not absolute_time:
            timestamps = (
                timestamps - start_time
            )

        plt.plot(
            timestamps,
            rtts,
            linewidth=1.0,
            label=f"Flow {flow}",
            alpha=0.7,
        )

        ax = plt.gca()

        ax.xaxis.set_major_locator(
            ticker.MultipleLocator(10)
        )

        ax.xaxis.set_minor_locator(
            ticker.MultipleLocator(1)
        )

        plotted = True

    if not plotted:
        plt.close()
        print("[WARN] RTT plot skipped.")
        return

    if absolute_time:
        plt.xlabel("Epoch time (s)")
    else:
        plt.xlabel("Time (s)")

    plt.ylabel("First-send-to-ACK delay (ms)")
    plt.title("TCP Packet-level Delivery Delay")
    plt.grid(
        True,
        alpha=0.3,
    )
    plt.legend()

    if rtt_ylim:
        plt.ylim(
            rtt_ylim[0],
            rtt_ylim[1],
        )
    plt.ylim(top=600)

    plt.tight_layout()
    plt.savefig(
        output_path,
        dpi=200,
    )
    plt.close()

    print(
        f"[INFO] RTT plot written: "
        f"{output_path}"
    )


def print_summary(
    rtt_values,
    ports,
    output_path=None,
):
    lines = []

    lines.append("[INFO] Summary")

    for flow in ports:
        rtts = rtt_values.get(
            flow,
            []
        )

        lines.append("")
        lines.append(f"Flow {flow}")

        if rtts:
            arr = np.array(rtts)

            lines.append(
                f"  RTT samples : {len(arr)}"
            )

            lines.append(
                f"  RTT mean    : "
                f"{np.mean(arr):.3f} ms"
            )

            lines.append(
                f"  RTT median  : "
                f"{np.median(arr):.3f} ms"
            )

            lines.append(
                f"  RTT p90     : "
                f"{np.percentile(arr, 90):.3f} ms"
            )

            lines.append(
                f"  RTT p95     : "
                f"{np.percentile(arr, 95):.3f} ms"
            )

            lines.append(
                f"  RTT p99     : "
                f"{np.percentile(arr, 99):.3f} ms"
            )

            lines.append(
                f"  RTT max     : "
                f"{np.max(arr):.3f} ms"
            )
        else:
            lines.append(
                "  RTT samples : 0"
            )

    # 하나의 문자열로 변환
    summary_text = "\n".join(lines)

    # 기존처럼 터미널에도 출력
    print()
    print(summary_text)

    # 파일에도 저장
    if output_path is not None:
        with output_path.open(
            "w",
            encoding="utf-8",
        ) as f:
            f.write(summary_text)
            f.write("\n")

        print(
            f"[INFO] RTT summary written: "
            f"{output_path}"
        )


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Plot packet-level TCP RTT for multiple flows."
        )
    )

    parser.add_argument(
        "experiment_dir",
        help=(
            "Experiment directory containing "
            "pcap_rtt.log"
        ),
    )

    parser.add_argument(
        "--ports",
        "-p",
        nargs="+",
        type=int,
        default=[20075, 20076],
        help=(
            "Flow ports. "
            "Default: 20075 20076"
        ),
    )

    parser.add_argument(
        "--absolute-time",
        action="store_true",
        help=(
            "Use epoch timestamp instead "
            "of relative experiment time."
        ),
    )

    parser.add_argument(
        "--rtt-min",
        type=float,
        default=None,
    )

    parser.add_argument(
        "--rtt-max",
        type=float,
        default=None,
    )

    args = parser.parse_args()

    experiment_dir = Path(
        args.experiment_dir
    ).resolve()

    rtt_log = (
        experiment_dir /
        "pcap_delivery_delay.log"
    )

    if not rtt_log.exists():
        raise SystemExit(
            f"[ERROR] Delivery delay log not found: "
            f"{rtt_log}"
        )

    ports = args.ports

    rtt_data = read_rtt_log(
        rtt_log,
        set(ports),
        sample_every=10,
    )

    rtt_values = read_rtt_values(
        rtt_log,
        set(ports),
    )

    start_time = find_global_start(
        rtt_data
    )

    if start_time is None:
        raise SystemExit(
            "[ERROR] No usable data."
        )

    rtt_ylim = None

    if (
        args.rtt_min is not None
        or args.rtt_max is not None
    ):
        ymin = (
            args.rtt_min
            if args.rtt_min is not None
            else 0
        )

        if args.rtt_max is not None:
            ymax = args.rtt_max
        else:
            all_rtts = [
                rtt
                for values in rtt_data.values()
                for _, rtt in values
            ]

            ymax = max(all_rtts)

        rtt_ylim = (
            ymin,
            ymax,
        )

    plot_rtt(
        rtt_data,
        ports,
        experiment_dir /
        "pcap_rtt.png",
        start_time,
        absolute_time=args.absolute_time,
        rtt_ylim=rtt_ylim,
    )

    # plot_retrans(
    #     retrans_data,
    #     ports,
    #     experiment_dir /
    #     "pcap_retrans.png",
    #     start_time,
    #     absolute_time=args.absolute_time,
    #     bin_size=args.bin,
    # )

    print_summary(
        rtt_values,
        ports,
        experiment_dir /
        "pcap_rtt_summary.txt",
    )


if __name__ == "__main__":
    main()