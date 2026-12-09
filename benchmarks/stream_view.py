#!/usr/bin/env python3
"""Live terminal view of the stream the coprocessor takes in (``stream.py``).

    python3 stream_view.py [--shm /catalyst-stream] [--channels 1] [--once]

Run it on the server while the stream runs, in a terminal of its own (``ssh -t``). It reads what
catalyst's ``stream_monitor`` coprocessor function publishes in shared memory: frame and loss
counts, a histogram of sample values, and the first samples of a recent frame, read as 16-bit
words. ``--channels N`` reads those samples as N interleaved channels, the channel varying
fastest, and draws each. ``--once`` prints one view and exits.
"""
import argparse
import curses
import mmap
import os
import struct
import time

MAGIC = 0x4D525453  # "STRM", stream_monitor_fn.cpp's kMagic
VERSION = 1
HEADER = struct.Struct("<IIQQQQQQIIQ")  # magic ... snap_frame, as stream_monitor_fn.cpp lays out
MAX_PLOTS = 8  # channels drawn at most
HIST_BINS = 256
SNAP_SAMPLES = 4096
HIST_OFF = HEADER.size
SNAP_OFF = HIST_OFF + 8 * HIST_BINS
SIZE = SNAP_OFF + 2 * SNAP_SAMPLES
STALE_S = 1.0  # no frame for this long: the stream has stopped
BARS = " ▁▂▃▄▅▆▇█"


def open_shm(name):
    """The monitor's shared memory, mapped read-only, or None until it exists."""
    path = "/dev/shm/" + name.lstrip("/")
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        if os.fstat(fd).st_size < SIZE:
            return None
        return mmap.mmap(fd, SIZE, prot=mmap.PROT_READ)
    finally:
        os.close(fd)


def read(m):
    """(header, histogram, samples), taken while the writer is not copying samples."""
    for _ in range(1000):
        seq = struct.unpack_from("<Q", m, 8)[0]
        if seq & 1:
            continue
        head = HEADER.unpack_from(m, 0)
        hist = struct.unpack_from(f"<{HIST_BINS}Q", m, HIST_OFF)
        snap = struct.unpack_from(f"<{head[9]}h", m, SNAP_OFF)
        if struct.unpack_from("<Q", m, 8)[0] == seq:
            return head, hist, snap
    return head, hist, snap


def braille(samples, width, height):
    """``samples`` as a line plot, ``width`` x ``height`` characters of braille dots."""
    cols, rows = 2 * width, 4 * height
    lo, hi = min(samples), max(samples)
    span = (hi - lo) or 1
    grid = [[0] * width for _ in range(height)]
    bits = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))
    prev = None
    for x in range(cols):
        chunk = samples[x * len(samples) // cols:(x + 1) * len(samples) // cols] or [samples[-1]]
        ys = [rows - 1 - (v - lo) * (rows - 1) // span for v in (min(chunk), max(chunk))]
        top, bottom = min(ys), max(ys)
        if prev is not None:  # join to the previous column so steep edges stay connected
            top, bottom = min(top, prev), max(bottom, prev)
        prev = rows - 1 - (chunk[-1] - lo) * (rows - 1) // span
        for y in range(top, bottom + 1):
            grid[y // 4][x // 2] |= bits[y % 4][x % 2]
    return lo, hi, ["".join(chr(0x2800 + b) for b in row) for row in grid]


def bars(hist, width, height):
    """The histogram in 64 bars of block characters across ``width``, ``height`` rows high."""
    n = 64
    per = len(hist) // n
    cols = [sum(hist[i:i + per]) for i in range(0, len(hist), per)]
    top = max(cols) or 1
    levels = [c * height * 8 // top for c in cols]
    step = max(1, width // n)
    rows = []
    for r in range(height - 1, -1, -1):
        rows.append("".join(BARS[min(8, max(0, lv - r * 8))] * step for lv in levels))
    return rows


def view(state, width, height, args, prev):
    """The lines of one view, and what the next one needs to work out rates."""
    head, hist, snap = state
    _, _, _, frames, lost, nbytes, first_ns, last_ns, frame_bytes, _, snap_frame = head
    now = time.monotonic()
    running = (time.clock_gettime_ns(time.CLOCK_MONOTONIC) - last_ns) / 1e9 < STALE_S
    rate = fps = 0.0
    if prev and now > prev[0]:
        dt = now - prev[0]
        rate = (nbytes - prev[2]) * 8 / dt / 1e9
        fps = (frames - prev[1]) / dt
    secs = (last_ns - first_ns) / 1e9
    avg = nbytes * 8 / secs / 1e9 if secs > 0 else 0.0
    lines = [
        f"stream monitor   /dev/shm/{args.shm.lstrip('/')}   "
        + ("running" if running else "stopped"),
        f"now      {rate:7.2f} Gb/s  {rate / 8:6.2f} GB/s  {fps:12,.0f} frames/s",
        f"overall  {avg:7.2f} Gb/s over {secs:.1f} s   frames {frames:,}   lost {lost:,}   "
        f"frame {frame_bytes / 1024:g} KiB",
    ]
    plot_w = max(20, width - 2)
    plot_h = max(4, (height - 12) * 2 // 3)
    hist_h = max(3, height - 12 - plot_h)
    if not snap:
        lines += ["waiting for the first frame"] + [""] * plot_h
    else:
        n = args.channels
        shown = max(1, min(n, MAX_PLOTS, plot_h // 3))
        each = plot_h // shown - 1
        lines.append(f"frame {snap_frame:,}: first {len(snap) // n:,} samples of each of {n} "
                     "channels" + (f", {shown} shown" if shown < n else ""))
        for ch in range(shown):
            lo, hi, plot = braille(list(snap[ch::n]), plot_w, each)
            lines.append(f" channel {ch}: {lo} to {hi}")
            lines += [" " + row for row in plot]
    lines.append("")
    lines.append("sample values, one in 1024, from -32768 (left) to 32767 (right)")
    lines += [" " + row for row in bars(hist, plot_w, hist_h)]
    lines.append("")
    lines.append("q quits" if not args.once else "")
    return lines, (now, frames, nbytes)


def run(scr, args):
    curses.curs_set(0)
    scr.nodelay(True)
    m, prev = None, None
    while True:
        if scr.getch() in (ord("q"), ord("Q")):
            return
        m = m or open_shm(args.shm)
        h, w = scr.getmaxyx()
        scr.erase()
        if m is None or struct.unpack_from("<I", m, 0)[0] != MAGIC:
            scr.addstr(0, 0, f"waiting for /dev/shm/{args.shm.lstrip('/')} (q quits)"[: w - 1])
        elif struct.unpack_from("<I", m, 4)[0] != VERSION:
            scr.addstr(0, 0, f"the monitor writes layout {struct.unpack_from('<I', m, 4)[0]}, this "
                             f"viewer reads {VERSION}: update one of them (q quits)"[: w - 1])
        else:
            lines, prev = view(read(m), w - 1, h, args, prev)
            for y, line in enumerate(lines[: h - 1]):
                scr.addstr(y, 0, line[: w - 1])
        scr.refresh()
        time.sleep(1 / args.hz)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shm", default="/catalyst-stream", help="the monitor's fn.shm name")
    ap.add_argument("--channels", type=int, default=1, help="interleaved channels in a frame")
    ap.add_argument("--hz", type=float, default=10, help="refreshes per second")
    ap.add_argument("--once", action="store_true", help="print one view and exit")
    args = ap.parse_args()
    if not 1 <= args.channels <= SNAP_SAMPLES:
        ap.error(f"--channels {args.channels}: 1 to {SNAP_SAMPLES}")
    if args.once:
        m = open_shm(args.shm)
        if m is None:
            raise SystemExit(f"no /dev/shm/{args.shm.lstrip('/')}: is the stream running?")
        first = read(m)
        time.sleep(0.5)
        lines, _ = view(read(m), 100, 40, args, (time.monotonic() - 0.5, first[0][3], first[0][5]))
        print("\n".join(lines))
        return
    curses.wrapper(run, args)


if __name__ == "__main__":
    main()
