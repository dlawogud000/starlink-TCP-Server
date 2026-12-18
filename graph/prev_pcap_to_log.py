#!/usr/bin/env python3
"""Extract unsmoothed, per-captured-data-segment TCP acknowledgement RTT.

Run on a SENDER-side capture containing data and returning ACKs:
    python prev_pcap_to_log.py server.pcap -p 20075 20076 -o results
Requires: pip install dpkt

Each eligible original segment produces one row at its first observed complete
acknowledgement (cumulative ACK or SACK). RTT = ack_time - send_time. This is
not first-transmission-to-eventual-delivery latency for retransmitted data:
segments overlapping a retransmission before acknowledgement are excluded.
Delayed ACK, ACK-path delay and genuine network queueing remain part of RTT.
Without SACK, cumulative acknowledgement can still include head-of-line recovery
waiting. These are passive estimates,
not an assertion that a particular segment triggered a particular ACK.

Sender offloads may combine wire packets: one row then describes a captured
segment, not necessarily one wire packet. Missing capture records cannot be
reconstructed. Out-of-order sender records below the sent high-water mark are
conservatively treated as retransmission/ambiguity, potentially losing samples.
IPv4 Ethernet, raw IP, Linux cooked v1/v2, classic PCAP and PCAPNG are supported.
Fragmented IPv4 and IPv6 are skipped. No packet timestamps are interpolated.

Compact output preserves the original log format:
    <ACK epoch seconds, 6 decimals> rtt_ms=<RTT, 3 decimals> flow=<server port>
One line per eligible segment; multiple lines may share the same ACK timestamp.
Connection addresses, sequence numbers, send times and ACK kind are deliberately
omitted to reduce log size. Matching still uses the full connection 4-tuple.
"""

import argparse
import struct
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import dpkt

MASK = (1 << 32) - 1


def unwrap(value, reference):
    """Nearest extended TCP sequence number; assumes <2**31 live sequence span."""
    if reference is None:
        return value
    return reference + ((value - reference + (1 << 31)) & MASK) - (1 << 31)


@dataclass
class Segment:
    start: int
    end: int
    sent: float
    ambiguous: bool = False
    reported: bool = False


@dataclass
class Flow:
    high: int = None
    cum_ack: int = None
    starts: list = field(default_factory=list)
    pending: list = field(default_factory=list)

    def send(self, seq, length, timestamp, stats):
        start = unwrap(seq, self.high)
        end = start + length
        if self.high is not None and start < self.high:
            # Catch exact repeats AND differently segmented/partial repeats.
            stats['retransmission_or_reordered_records'] += 1
            left = max(0, bisect_right(self.starts, start) - 1)
            right = bisect_left(self.starts, end)
            for seg in self.pending[left:right]:
                if seg.start < end and start < seg.end:
                    seg.ambiguous = True
            # A retransmission with a new tail is ambiguous as a whole. Retain
            # that tail only as an excluded range for later overlap detection.
            if end > self.high:
                self.starts.append(self.high)
                self.pending.append(Segment(self.high, end, timestamp, True))
        else:
            self.starts.append(start)
            self.pending.append(Segment(start, end, timestamp))
        self.high = end if self.high is None else max(self.high, end)

    def acknowledge(self, ack, sack_blocks, timestamp, stats):
        if self.high is None:
            return []
        ack = unwrap(ack, self.high)
        # An ACK beyond captured send data implies a capture gap. Do not assign
        # it to known packets, but advance the reference for subsequent sends.
        if ack > self.high:
            stats['acks_beyond_captured_data'] += 1
            self.high = ack
            self.pending.clear()
            self.starts.clear()
            self.cum_ack = ack
            return []
        cumulative = ack if self.cum_ack is None else max(ack, self.cum_ack)
        self.cum_ack = cumulative
        blocks = []
        for left, right in sack_blocks:
            left = unwrap(left, ack)
            right = unwrap(right, left)
            if cumulative <= left < right <= self.high:
                blocks.append((left, right))
        # Usually only a short newly acknowledged prefix is visited. SACK on a
        # duplicate ACK must still be processed (unlike the previous script).
        stop = bisect_left(self.starts, cumulative)
        indices = set(range(stop))
        for left, right in blocks:
            indices.update(range(bisect_left(self.starts, left),
                                 bisect_left(self.starts, right)))
        rows = []
        for index in sorted(indices):
            seg = self.pending[index]
            kind = ('cumulative' if seg.end <= cumulative else
                    'sack' if any(left <= seg.start and seg.end <= right
                                  for left, right in blocks) else None)
            if kind is None or seg.reported:
                continue
            seg.reported = True
            if seg.ambiguous:
                stats['retrans_ambiguous_skipped'] += 1
                continue
            if timestamp <= seg.sent:
                stats['nonpositive_rtt_skipped'] += 1
                continue
            rows.append((seg, kind))
        # Keep SACKed segments until cumulative ACK, so a later retransmission
        # cannot create a second sample. A sample already ACKed is never redone.
        remove = stop
        if remove and self.pending[remove - 1].end > cumulative:
            remove -= 1
        if remove:
            del self.pending[:remove]
            del self.starts[:remove]
        return rows


def decode_ipv4(buf, linktype):
    if linktype == 1:
        ip = dpkt.ethernet.Ethernet(buf).data
    elif linktype == 113:
        ip = dpkt.sll.SLL(buf).data
    elif linktype == 276:
        if len(buf) < 20 or struct.unpack('!H', buf[:2])[0] != 0x0800:
            return None
        ip = dpkt.ip.IP(buf[20:])
    elif linktype in (12, 101, 228):
        ip = dpkt.ip.IP(buf)
    else:
        raise ValueError(f'Unsupported capture link type: {linktype}')
    if not isinstance(ip, dpkt.ip.IP) or ip.offset or ip.mf:
        return None
    return ip


def sack_ranges(tcp):
    blocks = []
    for kind, data in dpkt.tcp.parse_opts(tcp.opts):
        if kind == 5 and data and len(data) % 8 == 0:
            values = struct.unpack('!' + 'I' * (len(data) // 4), data)
            blocks.extend(zip(values[::2], values[1::2]))
    return blocks


def extract_rtt(pcap_path, ports, output_path):
    allowed_ports = set(ports)
    flows = {}
    stats = Counter()
    output_path = Path(output_path)
    with open(pcap_path, 'rb') as source, output_path.open('w') as output:
        try:
            reader = dpkt.pcap.Reader(source)
        except (ValueError, dpkt.NeedData):
            source.seek(0)
            reader = dpkt.pcapng.Reader(source)
        linktype = reader.datalink()
        if linktype not in (1, 12, 101, 113, 228, 276):
            raise ValueError(f'Unsupported capture link type: {linktype}')
        for timestamp, buf in reader:
            stats['packets_examined'] += 1
            try:
                ip = decode_ipv4(buf, linktype)
                if ip is None or not isinstance(ip.data, dpkt.tcp.TCP):
                    continue
                tcp = ip.data
                # Wire payload length, even with header-only snaplen captures.
                length = ip.len - ip.hl * 4 - tcp.off * 4
                if tcp.off < 5 or length < 0 or len(tcp.opts) < tcp.off * 4 - 20:
                    raise ValueError('Truncated or malformed TCP header')
                blocks = sack_ranges(tcp)
            except (dpkt.UnpackError, ValueError, TypeError, struct.error):
                stats['malformed_or_truncated_skipped'] += 1
                continue
            if tcp.sport in allowed_ports and tcp.dport in allowed_ports:
                stats['ambiguous_port_direction_skipped'] += 1
                continue
            if tcp.sport in allowed_ports:
                key = (ip.src, tcp.sport, ip.dst, tcp.dport)
                is_data_direction = True
            elif tcp.dport in allowed_ports:
                key = (ip.dst, tcp.dport, ip.src, tcp.sport)
                is_data_direction = False
            else:
                continue
            if tcp.flags & dpkt.tcp.TH_SYN:
                # New connection incarnation, including reuse of a 4-tuple.
                flows.pop(key, None)
                continue
            if tcp.flags & dpkt.tcp.TH_RST:
                flows.pop(key, None)
                continue
            if is_data_direction:
                if length > 0:
                    flows.setdefault(key, Flow()).send(tcp.seq, length,
                                                       float(timestamp), stats)
                if tcp.flags & dpkt.tcp.TH_FIN and key in flows:
                    flow = flows[key]
                    fin_end = unwrap(tcp.seq, flow.high) + length + 1
                    flow.high = max(flow.high, fin_end)
            elif tcp.flags & dpkt.tcp.TH_ACK and key in flows:
                rows = flows[key].acknowledge(tcp.ack, blocks,
                                              float(timestamp), stats)
                for seg, kind in rows:
                    rtt = (float(timestamp) - seg.sent) * 1000
                    output.write(
                        f'{float(timestamp):.6f} rtt_ms={rtt:.3f} '
                        f'flow={key[1]}\n')
                    stats['rtt_samples'] += 1
                    stats[f'{kind}_samples'] += 1
            if stats['packets_examined'] % 1_000_000 == 0:
                print(f"[INFO] packets={stats['packets_examined']:,} "
                      f"RTT={stats['rtt_samples']:,}")
        stats['unacknowledged_captured_segments'] = sum(
            not seg.reported for flow in flows.values() for seg in flow.pending)
    for name, value in sorted(stats.items()):
        print(f'[INFO] {name}: {value:,}')
    return stats['rtt_samples']


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('pcap')
    parser.add_argument('--output-dir', '-o')
    parser.add_argument('--ports', '-p', nargs='+', type=int,
                        default=[20075, 20076], help='Sending server TCP ports')
    args = parser.parse_args()
    pcap_path = Path(args.pcap).resolve()
    if not pcap_path.is_file():
        parser.error(f'PCAP not found: {pcap_path}')
    if any(not 1 <= port <= 65535 for port in args.ports):
        parser.error('Ports must be between 1 and 65535')
    output_dir = Path(args.output_dir).resolve() if args.output_dir else pcap_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / 'pcap_delivery_delay.log'
    print('[INFO] Requires sender-side capture for end-to-end RTT interpretation.')
    count = extract_rtt(pcap_path, args.ports, output_path)
    print(f'[INFO] RTT log: {output_path} ({count:,} samples)')


if __name__ == '__main__':
    main()
