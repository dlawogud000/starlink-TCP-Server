#!/usr/bin/env python3

import argparse
from collections import defaultdict, deque
from pathlib import Path

import dpkt


UINT32 = 1 << 32
HALF32 = 1 << 31
MAX_SAMPLES_PER_ACK = 4


def get_conn_key(ip, tcp, allowed_ports):
    """
    Normalize a TCP connection so DATA and ACK direction
    produce the same key.

    key:
        (
            server_ip,
            server_port,
            client_ip,
            client_port,
        )
    """

    import socket

    src_ip = socket.inet_ntoa(ip.src)
    dst_ip = socket.inet_ntoa(ip.dst)

    src_port = tcp.sport
    dst_port = tcp.dport

    if src_port in allowed_ports:
        return (
            src_ip,
            src_port,
            dst_ip,
            dst_port,
        )

    if dst_port in allowed_ports:
        return (
            dst_ip,
            dst_port,
            src_ip,
            src_port,
        )

    return None


def get_tcp_payload_len(ip, tcp):
    """
    Return original TCP payload length from IP/TCP headers.

    Works even when tcpdump snaplen truncated the captured payload,
    as long as the complete IP/TCP headers were captured.
    """

    ip_header_len = ip.hl * 4
    tcp_header_len = tcp.off * 4

    payload_len = (
        ip.len
        - ip_header_len
        - tcp_header_len
    )

    return max(
        payload_len,
        0,
    )


def make_pcap_reader(f):
    """
    Create PCAP or PCAPNG reader.
    """

    try:
        return dpkt.pcap.Reader(f)

    except (
        ValueError,
        dpkt.dpkt.NeedData,
    ):
        f.seek(0)
        return dpkt.pcapng.Reader(f)


def detect_data_connections(
    pcap_path,
    ports,
):
    """
    Find the highest-traffic TCP connection
    for each iperf server port.
    """

    allowed_ports = set(ports)

    # conn_key -> bytes
    traffic = defaultdict(int)

    with pcap_path.open("rb") as f:
        reader = make_pcap_reader(f)

        for timestamp, buf in reader:
            try:
                eth = dpkt.ethernet.Ethernet(buf)
                ip = eth.data

                if not isinstance(ip, dpkt.ip.IP):
                    continue

                tcp = ip.data

                if not isinstance(tcp, dpkt.tcp.TCP):
                    continue

            except (
                dpkt.dpkt.NeedData,
                dpkt.dpkt.UnpackError,
            ):
                continue

            conn = get_conn_key(
                ip,
                tcp,
                allowed_ports,
            )

            if conn is None:
                continue

            # Only server -> client DATA matters
            # for selecting the data connection.
            if tcp.sport not in allowed_ports:
                continue

            payload_len = get_tcp_payload_len(
                ip,
                tcp,
            )

            if payload_len <= 0:
                continue

            traffic[conn] += payload_len

    # One largest connection per server port
    selected = {}

    for conn, total_bytes in traffic.items():
        server_port = conn[1]
        current = selected.get(server_port)

        if (
            current is None
            or total_bytes > current[1]
        ):
            selected[server_port] = (
                conn,
                total_bytes,
            )

    print()
    print("[INFO] Detected connections:")

    for conn, total_bytes in sorted(
        traffic.items(),
        key=lambda x: (
            x[0][1],
            -x[1],
        ),
    ):
        print(
            f"  "
            f"{conn[0]}:{conn[1]} <-> "
            f"{conn[2]}:{conn[3]} "
            f"traffic={total_bytes:,} bytes"
        )

    print()
    print("[INFO] Selected DATA connections:")

    selected_keys = set()

    for port in sorted(selected):
        conn, total_bytes = selected[port]

        selected_keys.add(conn)

        print(
            f"  Flow {port}: "
            f"{conn[0]}:{conn[1]} <-> "
            f"{conn[2]}:{conn[3]} "
            f"traffic={total_bytes:,} bytes"
        )

    return selected_keys


def seq_leq(a, b):
    """
    TCP 32-bit sequence-number comparison.

    Return True if a <= b in TCP sequence space.
    """
    return ((b - a) & 0xFFFFFFFF) < HALF32


def seq_end(seq, length):
    return (seq + length) & 0xFFFFFFFF


def select_evenly_spaced_segments(segments, max_samples):
    """
    Select at most max_samples entries, spread uniformly across the
    newly ACKed segment list.

    The first and last entries are always included when len(segments) > 1.
    If the number of segments is <= max_samples, all entries are returned.

    This avoids biasing the samples toward only the oldest or only the newest
    segment covered by a cumulative ACK.
    """
    n = len(segments)

    if n <= max_samples:
        return segments

    if max_samples <= 1:
        return [segments[-1]]

    indices = []

    for i in range(max_samples):
        idx = round(
            i * (n - 1)
            / (max_samples - 1)
        )

        # round() can theoretically produce the same index twice
        # for some combinations, so deduplicate while preserving order.
        if not indices or idx != indices[-1]:
            indices.append(idx)

    return [segments[i] for i in indices]


def extract_delivery_delay(
    pcap_path,
    ports,
    output_path,
):
    """
    Measure first-send-to-ACK delay.

    For each DATA byte range:

      first DATA transmission
             |
             | possible retransmission(s)
             |
             v
      cumulative ACK covering the byte range

    delay =
        ACK timestamp - FIRST transmission timestamp

    Duplicate ACKs do not create samples.

    Retransmitted ranges are NOT discarded.
    Instead, the first transmission timestamp is preserved.

    For one advancing cumulative ACK, all newly ACKed DATA ranges are first
    collected. If there are more than MAX_SAMPLES_PER_ACK ranges, at most
    MAX_SAMPLES_PER_ACK samples are retained, chosen evenly across the whole
    newly ACKed range. This preserves both older and newer ranges without
    letting one cumulative ACK create an excessive number of log lines.

    Current direction assumption:
      server port -> client = DATA
      client -> server port = ACK

    Therefore this directly matches server-side DOWNLINK PCAPs.
    """

    allowed_ports = set(ports)

    selected_connections = detect_data_connections(
        pcap_path,
        ports,
    )

    if not selected_connections:
        raise RuntimeError(
            "No DATA connections were detected."
        )

    # outstanding[flow]
    # Each entry:
    # {
    #     "seq": int,
    #     "end_seq": int,
    #     "first_send_time": float,
    #     "last_send_time": float,
    #     "tx_count": int,
    # }
    outstanding = defaultdict(deque)

    # Fast lookup for retransmissions having exactly
    # the same byte range.
    # flow -> {(seq, end_seq): segment dict}
    active_ranges = defaultdict(dict)

    # Previous cumulative ACK for each flow.
    last_ack = {}

    packet_count = 0
    data_count = 0
    ack_count = 0

    sample_count = 0
    retransmitted_sample_count = 0

    duplicate_ack_count = 0
    no_candidate_count = 0

    retransmission_count = 0

    print("[INFO] Reading PCAP directly with dpkt")
    print(f"[INFO] PCAP: {pcap_path}")
    print(f"[INFO] Ports: {sorted(allowed_ports)}")
    print(
        f"[INFO] Max samples per advancing ACK: "
        f"{MAX_SAMPLES_PER_ACK}"
    )

    with pcap_path.open("rb") as f:
        reader = make_pcap_reader(f)

        with output_path.open(
            "w",
            encoding="utf-8",
            buffering=1024 * 1024,
        ) as fout:

            for timestamp, buf in reader:
                packet_count += 1

                try:
                    eth = dpkt.ethernet.Ethernet(buf)

                except Exception:
                    continue

                ip = eth.data

                # IPv4 only.
                if not isinstance(ip, dpkt.ip.IP):
                    continue

                tcp = ip.data

                if not isinstance(tcp, dpkt.tcp.TCP):
                    continue

                src_port = tcp.sport
                dst_port = tcp.dport

                if (
                    src_port not in allowed_ports
                    and dst_port not in allowed_ports
                ):
                    continue

                # SYN/FIN/RST are not DATA samples.
                if tcp.flags & (
                    dpkt.tcp.TH_SYN
                    | dpkt.tcp.TH_FIN
                    | dpkt.tcp.TH_RST
                ):
                    continue

                # ==================================================
                # DATA direction:
                # server_port -> client
                # ==================================================
                if tcp.sport in allowed_ports:
                    conn = get_conn_key(
                        ip,
                        tcp,
                        allowed_ports,
                    )

                    if conn not in selected_connections:
                        continue

                    tcp_len = get_tcp_payload_len(
                        ip,
                        tcp,
                    )

                    if tcp_len <= 0:
                        continue

                    end = seq_end(
                        tcp.seq,
                        tcp_len,
                    )

                    key = (
                        tcp.seq,
                        end,
                    )

                    if key in active_ranges[conn]:
                        seg = active_ranges[conn][key]

                        seg["last_send_time"] = float(timestamp)
                        seg["tx_count"] += 1

                        retransmission_count += 1
                        continue

                    seg = {
                        "seq": tcp.seq,
                        "end_seq": end,
                        "first_send_time": float(timestamp),
                        "last_send_time": float(timestamp),
                        "tx_count": 1,
                    }

                    outstanding[conn].append(seg)
                    active_ranges[conn][key] = seg

                    data_count += 1

                # ==================================================
                # ACK direction:
                # client -> server_port
                # ==================================================
                elif tcp.dport in allowed_ports:
                    conn = get_conn_key(
                        ip,
                        tcp,
                        allowed_ports,
                    )

                    if conn not in selected_connections:
                        continue

                    flow = conn[1]

                    if not (
                        tcp.flags
                        & dpkt.tcp.TH_ACK
                    ):
                        continue

                    ack_count += 1

                    previous_ack = last_ack.get(conn)

                    if previous_ack is not None:
                        advance = (
                            tcp.ack
                            - previous_ack
                        ) & 0xFFFFFFFF

                        if (
                            advance == 0
                            or advance >= HALF32
                        ):
                            duplicate_ack_count += 1
                            continue

                    last_ack[conn] = tcp.ack

                    q = outstanding[conn]
                    acked_segments = []

                    # Collect every outstanding DATA range newly covered
                    # by this advancing cumulative ACK.
                    while q:
                        seg = q[0]

                        if not seq_leq(
                            seg["end_seq"],
                            tcp.ack,
                        ):
                            break

                        seg = q.popleft()

                        key = (
                            seg["seq"],
                            seg["end_seq"],
                        )

                        active_ranges[conn].pop(
                            key,
                            None,
                        )

                        acked_segments.append(seg)

                    if not acked_segments:
                        no_candidate_count += 1
                        continue

                    sampled_segments = select_evenly_spaced_segments(
                        acked_segments,
                        MAX_SAMPLES_PER_ACK,
                    )

                    ack_ts = float(timestamp)

                    for candidate in sampled_segments:
                        delay_ms = (
                            ack_ts
                            - candidate["first_send_time"]
                        ) * 1000.0

                        if delay_ms <= 0:
                            continue

                        retransmitted = int(
                            candidate["tx_count"] > 1
                        )

                        if retransmitted:
                            retransmitted_sample_count += 1

                        # Keep the log format compact and compatible with
                        # the existing plotting scripts. Do not append ACK
                        # count / sampled count metadata.
                        fout.write(
                            f"{ack_ts:.9f} "
                            f"delay_ms={delay_ms:.3f} "
                            f"flow={flow}\n"
                        )

                        sample_count += 1

                # Progress report for very large BBR PCAPs.
                if (
                    packet_count
                    % 1_000_000
                    == 0
                ):
                    print(
                        f"[INFO] "
                        f"packets={packet_count:,} "
                        f"samples={sample_count:,} "
                        f"retrans={retransmission_count:,}"
                    )

    print()
    print("[INFO] Delivery-delay extraction finished")

    print(
        f"  Packets examined        : "
        f"{packet_count:,}"
    )

    print(
        f"  DATA packets            : "
        f"{data_count:,}"
    )

    print(
        f"  ACK packets             : "
        f"{ack_count:,}"
    )

    print(
        f"  Delay samples           : "
        f"{sample_count:,}"
    )

    print(
        f"  Retransmission packets  : "
        f"{retransmission_count:,}"
    )

    print(
        f"  Samples w/ retrans      : "
        f"{retransmitted_sample_count:,}"
    )

    print(
        f"  Duplicate ACK skipped   : "
        f"{duplicate_ack_count:,}"
    )

    print(
        f"  ACK without candidate   : "
        f"{no_candidate_count:,}"
    )

    return sample_count


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Extract TCP first-send-to-ACK delivery delay directly "
            "from PCAP using dpkt. For each advancing ACK, record at "
            "most 8 evenly distributed newly-ACKed DATA samples."
        )
    )

    parser.add_argument(
        "pcap",
        help="Input PCAP/PCAPNG file",
    )

    parser.add_argument(
        "--output-dir",
        "-o",
        default=None,
        help=(
            "Output directory. "
            "Default: directory containing PCAP."
        ),
    )

    parser.add_argument(
        "--ports",
        "-p",
        nargs="+",
        type=int,
        default=[
            20075,
            20076,
        ],
        help=(
            "TCP server ports. "
            "Default: 20075 20076"
        ),
    )

    args = parser.parse_args()

    pcap_path = Path(args.pcap).resolve()

    if not pcap_path.exists():
        raise SystemExit(
            f"[ERROR] PCAP not found: "
            f"{pcap_path}"
        )

    if args.output_dir:
        output_dir = Path(
            args.output_dir
        ).resolve()
    else:
        output_dir = pcap_path.parent

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_path = (
        output_dir
        / "pcap_dd.log"
    )

    try:
        count = extract_delivery_delay(
            pcap_path,
            args.ports,
            output_path,
        )

    except RuntimeError as e:
        raise SystemExit(
            f"[ERROR] {e}"
        )

    print()
    print(
        f"[INFO] Output: "
        f"{output_path}"
    )

    print(
        f"[INFO] Samples: "
        f"{count:,}"
    )


if __name__ == "__main__":
    main()
