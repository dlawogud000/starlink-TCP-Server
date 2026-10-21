#!/usr/bin/env python3

import argparse
import socket
from collections import defaultdict, deque
from pathlib import Path

import dpkt


def ip_to_str(raw):
    try:
        return socket.inet_ntop(socket.AF_INET, raw)
    except Exception:
        return ""


def seq_leq(a, b):
    """
    TCP 32-bit sequence-number comparison.
    True if a <= b in TCP sequence space.
    """
    return ((b - a) & 0xFFFFFFFF) < 0x80000000


def seq_end(seq, length):
    return (seq + length) & 0xFFFFFFFF


def extract_rtt(
    pcap_path,
    ports,
    output_path,
):
    allowed_ports = set(ports)

    # flow -> deque of outstanding original transmissions
    outstanding = defaultdict(deque)

    # flow -> {(seq, end_seq): segment}
    active_ranges = defaultdict(dict)

    # byte ranges known to have been retransmitted
    ambiguous_ranges = defaultdict(set)

    # flow -> previous cumulative ACK
    last_ack = {}

    rtt_count = 0
    retrans_ambiguous = 0
    dup_ack_count = 0
    no_candidate = 0
    packet_count = 0

    print("[INFO] Reading PCAP directly with dpkt...")
    print(f"[INFO] PCAP: {pcap_path}")

    with open(pcap_path, "rb") as f:

        #
        # pcap / pcapng 자동 판별
        #
        try:
            reader = dpkt.pcap.Reader(f)
        except (ValueError, dpkt.dpkt.NeedData):
            f.seek(0)
            reader = dpkt.pcapng.Reader(f)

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

                #
                # SYN / FIN / RST는 RTT data matching에서 제외
                #
                if tcp.flags & (
                    dpkt.tcp.TH_SYN
                    | dpkt.tcp.TH_FIN
                    | dpkt.tcp.TH_RST
                ):
                    continue

                seq = tcp.seq
                ack = tcp.ack
                tcp_len = len(tcp.data)

                #
                # 현재 downlink 기준:
                #
                # server_port -> client
                # = DATA
                #
                if src_port in allowed_ports:

                    flow = src_port

                    if tcp_len <= 0:
                        continue

                    end = seq_end(
                        seq,
                        tcp_len,
                    )

                    key = (
                        seq,
                        end,
                    )

                    #
                    # 같은 range가 다시 나타나면
                    # retransmission으로 간주
                    #
                    if key in active_ranges[flow]:

                        ambiguous_ranges[flow].add(
                            key
                        )

                        active_ranges[
                            flow
                        ][key]["ambiguous"] = True

                        continue

                    seg = {
                        "seq": seq,
                        "end_seq": end,
                        "send_time": float(timestamp),
                        "ambiguous": False,
                    }

                    outstanding[flow].append(
                        seg
                    )

                    active_ranges[
                        flow
                    ][key] = seg

                #
                # client -> server
                # = ACK
                #
                elif dst_port in allowed_ports:

                    flow = dst_port

                    #
                    # ACK flag가 없는 packet 제외
                    #
                    if not (
                        tcp.flags
                        & dpkt.tcp.TH_ACK
                    ):
                        continue

                    previous_ack = last_ack.get(
                        flow
                    )

                    #
                    # duplicate ACK 또는
                    # 이전 ACK로 돌아간 경우 제외
                    #
                    if previous_ack is not None:

                        advance = (
                            ack - previous_ack
                        ) & 0xFFFFFFFF

                        if (
                            advance == 0
                            or advance >= 0x80000000
                        ):
                            dup_ack_count += 1
                            continue

                    last_ack[flow] = ack

                    q = outstanding[flow]

                    candidate = None

                    #
                    # cumulative ACK에 의해
                    # 새롭게 ACK된 segment 제거
                    #
                    while q:
                        seg = q[0]

                        if not seq_leq(
                            seg["end_seq"],
                            ack,
                        ):
                            break

                        seg = q.popleft()

                        key = (
                            seg["seq"],
                            seg["end_seq"],
                        )

                        active_ranges[
                            flow
                        ].pop(
                            key,
                            None,
                        )

                        #
                        # retransmission된 byte range는
                        # RTT sample에서 제외
                        #
                        if (
                            seg["ambiguous"]
                            or key
                            in ambiguous_ranges[
                                flow
                            ]
                        ):
                            retrans_ambiguous += 1
                            continue

                        candidate = seg

                    if candidate is None:
                        no_candidate += 1
                        continue

                    rtt_ms = (
                        float(timestamp)
                        - candidate[
                            "send_time"
                        ]
                    ) * 1000.0

                    if rtt_ms <= 0:
                        continue

                    fout.write(
                        f"{float(timestamp):.6f} "
                        f"rtt_ms={rtt_ms:.3f} "
                        f"flow={flow}\n"
                    )

                    rtt_count += 1

                #
                # 진행 상황 확인
                #
                if (
                    packet_count % 1_000_000
                    == 0
                ):
                    print(
                        f"[INFO] packets="
                        f"{packet_count:,} "
                        f"RTT="
                        f"{rtt_count:,}"
                    )

    print()
    print("[INFO] Finished")
    print(
        f"  Packets examined       : "
        f"{packet_count:,}"
    )
    print(
        f"  RTT samples            : "
        f"{rtt_count:,}"
    )
    print(
        f"  Retrans ambiguous skip : "
        f"{retrans_ambiguous:,}"
    )
    print(
        f"  Duplicate ACK skip     : "
        f"{dup_ack_count:,}"
    )
    print(
        f"  No candidate ACK       : "
        f"{no_candidate:,}"
    )

    return rtt_count


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Extract TCP RTT directly from PCAP "
            "without tshark."
        )
    )

    parser.add_argument(
        "pcap",
    )

    parser.add_argument(
        "--output-dir",
        "-o",
        default=None,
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
    )

    args = parser.parse_args()

    pcap_path = Path(
        args.pcap
    ).resolve()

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
        output_dir = (
            pcap_path.parent
        )

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    output_path = (
        output_dir
        / "pcap_dd.log"
    )

    count = extract_rtt(
        pcap_path,
        args.ports,
        output_path,
    )

    print()
    print(
        f"[INFO] RTT log: "
        f"{output_path}"
    )
    print(
        f"[INFO] RTT samples: "
        f"{count:,}"
    )


if __name__ == "__main__":
    main()