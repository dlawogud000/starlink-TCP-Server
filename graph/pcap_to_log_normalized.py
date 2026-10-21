#!/usr/bin/env python3

import argparse
import math
import re
from pathlib import Path
import numpy as np


LINE_RE = re.compile(
    r"^(?P<ts>\d+(?:\.\d+)?)\s+"
    r"delay_ms=(?P<delay>\d+(?:\.\d+)?)\s+"
    r"flow=(?P<flow>\d+)"
)


def parse_line(line):
    m = LINE_RE.match(line.strip())

    if not m:
        return None

    return {
        "timestamp": float(m.group("ts")),
        "delay_ms": float(m.group("delay")),
        "flow": int(m.group("flow")),
    }


def get_period_id(timestamp, offset, period_sec):
    """
    Return the 15-second interval index.

    Example:
        offset = 100.0
        period = 15

        [100, 115) -> 0
        [115, 130) -> 1
        [85, 100)  -> -1
    """
    return math.floor(
        (timestamp - offset) / period_sec
    )


def normalize_log(
    input_path,
    output_path,
    baseline_path,
    period_sec,
    offset,
    baseline_scope,
):
    #
    # --------------------------------------------------
    # First pass:
    # Find minimum delay of each period.
    #
    # shared:
    #   baseline[period]
    #
    # flow:
    #   baseline[(period, flow)]
    # --------------------------------------------------
    #
    samples_by_period = {}

    first_timestamp = None
    parsed_count = 0

    with input_path.open(
        "r",
        encoding="utf-8",
    ) as f:

        for line in f:

            sample = parse_line(line)

            if sample is None:
                continue

            parsed_count += 1

            ts = sample["timestamp"]
            delay = sample["delay_ms"]
            flow = sample["flow"]

            if first_timestamp is None:
                first_timestamp = ts

            #
            # If no explicit offset was supplied,
            # align periods to the first sample.
            #
            current_offset = (
                first_timestamp
                if offset is None
                else offset
            )

            period_id = get_period_id(
                ts,
                current_offset,
                period_sec,
            )

            if baseline_scope == "flow":
                key = (period_id, flow)
            else:
                key = period_id

            if key not in samples_by_period:
                samples_by_period[key] = []

            samples_by_period[key].append(delay)

    if first_timestamp is None:
        raise RuntimeError(
            "No valid delay samples found."
        )
    
    baselines = {}

    for key, values in samples_by_period.items():
        baselines[key] = float(
            np.percentile(values, 1)
        )

    actual_offset = (
        first_timestamp
        if offset is None
        else offset
    )

    #
    # --------------------------------------------------
    # Write baseline information.
    # --------------------------------------------------
    #
    with baseline_path.open(
        "w",
        encoding="utf-8",
    ) as fout:

        if baseline_scope == "shared":

            for period_id in sorted(baselines):

                baseline = baselines[
                    period_id
                ]

                period_start = (
                    actual_offset
                    + period_id * period_sec
                )

                period_end = (
                    period_start
                    + period_sec
                )

                fout.write(
                    f"period={period_id} "
                    f"start={period_start:.6f} "
                    f"end={period_end:.6f} "
                    f"baseline_ms={baseline:.3f}\n"
                )

        else:

            for key in sorted(baselines):

                period_id, flow = key

                baseline = baselines[key]

                period_start = (
                    actual_offset
                    + period_id * period_sec
                )

                period_end = (
                    period_start
                    + period_sec
                )

                fout.write(
                    f"period={period_id} "
                    f"flow={flow} "
                    f"start={period_start:.6f} "
                    f"end={period_end:.6f} "
                    f"baseline_ms={baseline:.3f}\n"
                )

    #
    # --------------------------------------------------
    # Second pass:
    # subtract period baseline from each raw delay.
    # --------------------------------------------------
    #
    output_count = 0

    with input_path.open(
        "r",
        encoding="utf-8",
    ) as fin, output_path.open(
        "w",
        encoding="utf-8",
        buffering=1024 * 1024,
    ) as fout:

        for line in fin:

            sample = parse_line(line)

            if sample is None:
                continue

            ts = sample["timestamp"]
            raw_delay = sample["delay_ms"]
            flow = sample["flow"]

            period_id = get_period_id(
                ts,
                actual_offset,
                period_sec,
            )

            if baseline_scope == "flow":
                key = (period_id, flow)
            else:
                key = period_id

            baseline = baselines[key]

            normalized = (
                raw_delay - baseline
            )

            #
            # Floating point safety.
            #
            if normalized < 0 and normalized > -1e-9:
                normalized = 0.0

            fout.write(
                f"{ts:.6f} "
                f"delay_ms={normalized:.3f} "
                f"raw_delay_ms={raw_delay:.3f} "
                f"baseline_ms={baseline:.3f} "
                f"flow={flow} "
                f"period={period_id}\n"
            )

            output_count += 1

    print()
    print("[INFO] Normalization finished")
    print(
        f"  Input samples : {parsed_count:,}"
    )
    print(
        f"  Output samples: {output_count:,}"
    )
    print(
        f"  Period        : {period_sec:.3f} s"
    )
    print(
        f"  Offset        : {actual_offset:.6f}"
    )
    print(
        f"  Scope         : {baseline_scope}"
    )
    print(
        f"  Output        : {output_path}"
    )
    print(
        f"  Baselines     : {baseline_path}"
    )


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Normalize pcap_delivery_delay.log "
            "by subtracting the minimum delay "
            "of each periodic interval."
        )
    )

    parser.add_argument(
        "log",
        help="Input pcap_delivery_delay.log",
    )

    parser.add_argument(
        "--period-sec",
        type=float,
        default=15.0,
        help=(
            "Period length in seconds. "
            "Default: 15"
        ),
    )

    parser.add_argument(
        "--offset",
        type=float,
        default=None,
        help=(
            "Reference timestamp for period boundaries. "
            "If omitted, the first sample timestamp is used."
        ),
    )

    parser.add_argument(
        "--baseline-scope",
        choices=[
            "shared",
            "flow",
        ],
        default="shared",
        help=(
            "shared: one baseline for all flows "
            "in each period. "
            "flow: separate baseline per flow. "
            "Default: shared"
        ),
    )

    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Normalized output log path. "
            "Default: pcap_delivery_delay_normalized.log"
        ),
    )

    args = parser.parse_args()

    input_path = Path(
        args.log
    ).resolve()

    if not input_path.exists():
        raise SystemExit(
            f"[ERROR] File not found: "
            f"{input_path}"
        )

    if args.output:
        output_path = Path(
            args.output
        ).resolve()
    else:
        output_path = (
            input_path.parent
            / "pcap_delivery_delay_normalized.log"
        )

    baseline_path = (
        output_path.parent
        / "pcap_delivery_delay_baseline.log"
    )

    try:
        normalize_log(
            input_path=input_path,
            output_path=output_path,
            baseline_path=baseline_path,
            period_sec=args.period_sec,
            offset=args.offset,
            baseline_scope=args.baseline_scope,
        )

    except RuntimeError as e:
        raise SystemExit(
            f"[ERROR] {e}"
        )


if __name__ == "__main__":
    main()