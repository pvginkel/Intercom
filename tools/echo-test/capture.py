"""The network side of a run: the paced far-end stream out, the mic stream and the AFE dump in.

The far-end stream is IntercomServer's (esp-audio-support's README, "The wire"): each datagram a 4-byte
big-endian counter, then PCM16LE mono; 20 ms a datagram; the first 500 ms go out ahead of real time
and the sender stays that far ahead. The device's mic stream comes back in the same format
(main/Device.cpp, send_audio).

The AFE dump: each datagram a 16-byte header, then PCM16LE. Bytes 0-3 "ICD1"; 4-7 uint32 LE datagram
sequence, one counter across kinds from 0 at `dump` start; 8-11 uint32 LE index of the datagram's
first frame within its kind's stream; 12 kind (0: AFE input, mic and reference interleaved; 1: AFE
output, mono); 13 channel count; 14-15 zero.
"""

import errno
import socket
import struct
import threading
import time
from collections import Counter

import numpy as np

CHUNK_MS = 20
PREBUFFER_MS = 500
PREBUFFER_SPREAD_MS = 100
STALL_RESET_MS = 60

DUMP_MAGIC = b"ICD1"
DUMP_HEADER = struct.Struct("<4sIIBBH")
DUMP_KINDS = {0: ("afe_input", 2), 1: ("afe_output", 1)}


def bind_udp(port, retry_s=90.0):
    """A UDP socket on 0.0.0.0:port; while another process holds the port, it waits and retries."""
    deadline = time.monotonic() + retry_s
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        try:
            sock.bind(("0.0.0.0", port))
            return sock
        except OSError as error:
            sock.close()
            if error.errno != errno.EADDRINUSE or time.monotonic() > deadline:
                raise
            print(f"UDP port {port} is in use; retrying", flush=True)
            time.sleep(2)


class Receiver(threading.Thread):
    """Keeps every datagram that reaches a socket, with its arrival time."""

    def __init__(self, sock, name):
        super().__init__(name=name, daemon=True)
        self.sock = sock
        self.sock.settimeout(0.2)
        self.datagrams = []
        self.senders = Counter()
        self._stop_event = threading.Event()

    def run(self):
        while not self._stop_event.is_set():
            try:
                data, sender = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self.datagrams.append((time.monotonic(), data))
            self.senders[f"{sender[0]}:{sender[1]}"] += 1

    def stop(self):
        self._stop_event.set()
        self.join(2)
        self.sock.close()


def send_stream(pcm, address, rate, counter=0):
    """Streams int16 PCM to the device, paced as IntercomServer paces it. Answers the send log."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("", 0))
    chunk = rate * CHUNK_MS // 1000
    prebuffer_chunks = PREBUFFER_MS // CHUNK_MS
    payload = pcm.astype("<i2").tobytes()
    chunk_bytes = chunk * 2
    stalls = 0
    start = time.monotonic()
    first_send = None
    try:
        for index, offset in enumerate(range(0, len(payload), chunk_bytes)):
            due = start + max(index * PREBUFFER_SPREAD_MS / prebuffer_chunks, index * CHUNK_MS - PREBUFFER_MS) / 1000
            now = time.monotonic()
            if due > now:
                time.sleep(due - now)
            elif now - due > STALL_RESET_MS / 1000:
                start += now - due
                stalls += 1
            sock.sendto(((counter + index) & 0xFFFFFFFF).to_bytes(4, "big") + payload[offset : offset + chunk_bytes], address)
            if first_send is None:
                first_send = time.monotonic()
        last_send = time.monotonic()
    finally:
        source_port = sock.getsockname()[1]
        sock.close()
    return {
        "packets": index + 1,
        "source_port": source_port,
        "first_send": first_send,
        "last_send": last_send,
        "stalls": stalls,
    }


def reassemble_stream(datagrams):
    """The mic stream as int16, each packet placed by its counter; and what was missing or out of order."""
    packets = [(int.from_bytes(data[:4], "big"), data[4:]) for _, data in datagrams if len(data) > 4]
    stats = {"datagrams": len(datagrams), "packets": len(packets)}
    if not packets:
        return np.zeros(0, np.int16), stats
    sizes = Counter(len(payload) for _, payload in packets)
    packet_bytes = sizes.most_common(1)[0][0]
    packet_samples = packet_bytes // 2
    first = min(counter for counter, _ in packets)
    last = max(counter for counter, _ in packets)
    out = np.zeros((last - first + 1) * packet_samples, np.int16)
    seen = set()
    duplicates = reordered = 0
    previous = None
    for counter, payload in packets:
        if counter in seen:
            duplicates += 1
            continue
        seen.add(counter)
        if previous is not None and counter < previous:
            reordered += 1
        previous = counter if previous is None else max(previous, counter)
        samples = np.frombuffer(payload[: len(payload) // 2 * 2], "<i2")
        position = (counter - first) * packet_samples
        samples = samples[: len(out) - position]
        out[position : position + len(samples)] = samples
    stats.update(
        {
            "packet_bytes": packet_bytes,
            "packet_sizes": {str(size): count for size, count in sizes.items()},
            "first_counter": first,
            "last_counter": last,
            "missing": (last - first + 1) - len(seen),
            "duplicates": duplicates,
            "reordered": reordered,
            "first_arrival": datagrams[0][0],
            "last_arrival": datagrams[-1][0],
        }
    )
    return out, stats


def reassemble_dump(datagrams):
    """Each kind's frames, placed by frame index, as an int16 array (frames x channels), and the stats."""
    invalid = 0
    sequences = []
    kinds = {}
    for _, data in datagrams:
        if len(data) < DUMP_HEADER.size:
            invalid += 1
            continue
        magic, sequence, frame, kind, channels, reserved = DUMP_HEADER.unpack_from(data)
        pcm = data[DUMP_HEADER.size :]
        if magic != DUMP_MAGIC or kind not in DUMP_KINDS or channels != DUMP_KINDS[kind][1] or reserved != 0:
            invalid += 1
            continue
        if len(pcm) % (2 * channels):
            invalid += 1
            continue
        sequences.append(sequence)
        kinds.setdefault(kind, []).append((frame, np.frombuffer(pcm, "<i2").reshape(-1, channels)))

    stats = {"datagrams": len(datagrams), "invalid": invalid}
    if sequences:
        unique = sorted(set(sequences))
        gaps = [(a, b) for a, b in zip(unique, unique[1:]) if b - a > 1]
        out_of_order = sum(1 for a, b in zip(sequences, sequences[1:]) if b < a)
        stats["sequence"] = {
            "first": unique[0],
            "last": unique[-1],
            "missing": unique[-1] - unique[0] + 1 - len(unique),
            "gaps": len(gaps),
            "gap_list": [[a + 1, b - 1] for a, b in gaps[:50]],
            "duplicates": len(sequences) - len(unique),
            "out_of_order": out_of_order,
        }

    arrays = {}
    for kind, chunks in sorted(kinds.items()):
        name, channels = DUMP_KINDS[kind]
        first = min(frame for frame, _ in chunks)
        end = max(frame + len(samples) for frame, samples in chunks)
        out = np.zeros((end - first, channels), np.int16)
        covered = np.zeros(end - first, bool)
        overlaps = 0
        for frame, samples in chunks:
            position = frame - first
            if covered[position : position + len(samples)].any():
                overlaps += 1
            out[position : position + len(samples)] = samples
            covered[position : position + len(samples)] = True
        sizes = Counter(len(samples) for _, samples in chunks)
        arrays[name] = out
        stats[name] = {
            "datagrams": len(chunks),
            "first_frame": first,
            "frames": end - first,
            "missing_frames": int((~covered).sum()),
            "overlapping_datagrams": overlaps,
            "frames_per_datagram": {str(size): count for size, count in sizes.items()},
        }
    return arrays, stats
