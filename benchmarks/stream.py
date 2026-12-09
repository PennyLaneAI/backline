#!/usr/bin/env python3
"""Send test data from the board to the server.

The board needs the HSB bitstream, with ``[vpk] bitstream = "hsb"`` in the machines file.
Run at full rate until Ctrl-C, or choose a rate and duration::

    ./stream.py
    ./stream.py --seconds 60 --gbps 40 --frame-kib 64 --slots 256 --pages 8

To watch the data, run the viewer on the server in a second terminal::

    scp stream_view.py <server>: && ssh -t <server> python3 stream_view.py

HSB's data generator sends a 16-bit counter by default. Add ``--pattern prbs`` for
pseudo-random data: each 64-byte block contains a new starting value followed by that value
plus 1 through 31, all stored as 16-bit words.

On the server, the CPU coprocessor calls Catalyst's ``stream_monitor`` for each frame. The
monitor writes counts, a histogram and recent samples to shared memory for the viewer.
When the run ends, the coprocessor log reports received and lost frames.
"""
import argparse
import time

import pennylane2 as qp
from catalyst import qjit
from catalyst.executor import Executor

import placement
from placement import REMOTE_CPU_COPROC, REMOTE_VPK_CTRL

PREFIX = "__catalyst__transport__"
OPERATIONS = {
    "create": "(str, str, i32, str) -> ptr",  # backend_lib, config, role, key
    "connect": "(ptr, str, u16) -> i32",  # session, peer, oob_port
    "connect_async": "(ptr, str, u16) -> i64",  # ... -> token
    "exchange_keys": "(ptr) -> i32",
    "exchange_keys_async": "(ptr) -> i64",  # -> token
    "await": "(i64) -> i32",  # token
    "establish_channel": "(ptr, str) -> i32",  # session, transport
    "set_coprocessor_fn": "(ptr, str) -> i32",  # session, symbol
    "set_message_sizes": "(ptr, u32, u64, u64) -> i32",  # session, work_item, in, out
    "start": "(ptr) -> i32",
    "start_benchmark": "(ptr, u32, u32, u32, out, u64, out) -> i32",
    "stop": "(ptr) -> i32",
    "destroy": "(ptr) -> i32",
}
for _name, _spec in OPERATIONS.items():
    qp.runtime_declare(f"{PREFIX}{_name}__wrapper", _spec)

ROLE_CONTROLLER = 0
ROLE_COPROCESSOR = 1
CTRL_LIB = placement.VPK_CTRL_LIB
COPROC_LIB = "libcatalyst_transport_cpu_verbs_coprocessor.so"
MONITOR_LIB = "libstream_monitor_coprocessor_cpu.so"
MONITOR_FN = "stream_monitor"
SESSION = "stream-coproc"
CFG_MAX = 255  # a config travels as a 256-byte string operand, NUL included
_RUNTIME_LIBS = ["librt_transport.so", "librt_capi.so"]
_DEVICE_RUNTIME = "librtd_null_qubit.so"


def call(op, *args, at, out_bytes=0):
    """One dispatched transport call, on the executor at ``at``."""
    return qp.runtime_call(f"{PREFIX}{op}__wrapper", *args, address=at, out_bytes=out_bytes)


def _parse_args():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=0.0,
                    help="stop after this long; 0 = keep streaming until Ctrl-C")
    ap.add_argument("--gbps", type=float, default=0.0,
                    help="what the source offers, Gb/s; 0 = as fast as the link goes")
    ap.add_argument("--frame-kib", type=int, default=64, help="frame size = ring slot, KiB")
    ap.add_argument("--pattern", choices=("counter", "prbs"), default="counter",
                    help="what HSB's data generator sends")
    ap.add_argument("--slots", type=int, default=256, help="ring slots, a power of two <= 4096")
    ap.add_argument("--pages", type=int, default=8,
                    help="128 B pages per packet; 8 fits a 1024 B RoCE path MTU")
    ap.add_argument("--shm", default="/catalyst-stream", help="where the monitor publishes")
    ap.add_argument("--no-monitor", action="store_true",
                    help="only count frames, without the monitor function")
    return ap.parse_args()


def _check(what, cfg):
    if len(cfg) > CFG_MAX:
        raise SystemExit(f"{what} config is {len(cfg)} B, more than {CFG_MAX} B: {cfg}")
    return cfg


def main():
    args = _parse_args()
    if placement.VPK_BITSTREAM != "hsb":
        raise SystemExit(f"the board carries the {placement.VPK_BITSTREAM} bitstream; "
                         'streaming needs [vpk] bitstream = "hsb"')
    slots = args.slots
    if slots < 1 or slots > 4096 or slots & (slots - 1):
        raise SystemExit(f"--slots {slots}: a power of two up to 4096")

    frame_bytes = args.frame_kib * 1024
    ctrl_cfg = _check("controller", REMOTE_VPK_CTRL["init_args"]["config"]
                      + f";stream=1;stream_gbps={args.gbps}"
                      + f";stream_pages={args.pages};stream_pattern={args.pattern}")
    coproc_cfg = _check("coprocessor", REMOTE_CPU_COPROC["init_args"]["config"]
                        + f";stream={frame_bytes};frame_slots={slots}"
                        + f";fn.shm={args.shm}")
    peer, port = REMOTE_CPU_COPROC["endpoint"].host, REMOTE_CPU_COPROC["endpoint"].port

    ctrl_opts = REMOTE_VPK_CTRL["executor_options"]
    controller = Executor(name="fpga-controller", **{
        **ctrl_opts, "plugins": [*(ctrl_opts.get("plugins") or []), *_RUNTIME_LIBS,
                                 _DEVICE_RUNTIME]})
    coproc_opts = REMOTE_CPU_COPROC["executor_options"]
    coprocessor = Executor(name="cpu-coproc", **{
        **coproc_opts, "plugins": [*(coproc_opts.get("plugins") or []), *_RUNTIME_LIBS,
                                   MONITOR_LIB]})
    fn = "" if args.no_monitor else MONITOR_FN

    print(f"[config] controller:  {ctrl_cfg}")
    print(f"[config] coprocessor: {coproc_cfg}")
    with controller.launch(), coprocessor.launch():
        ctrl, coproc = controller.address, coprocessor.address

        @qjit
        def open_stream():
            """Connect the two sides and start the source; it keeps sending after this returns."""
            co = call("create", COPROC_LIB, coproc_cfg, ROLE_COPROCESSOR, SESSION, at=coproc)
            ct = call("create", CTRL_LIB, ctrl_cfg, ROLE_CONTROLLER, SESSION, at=ctrl)

            token = call("connect_async", co, peer, port, at=coproc)
            call("connect", ct, peer, port, at=ctrl)
            call("await", token, at=coproc)
            token = call("exchange_keys_async", co, at=coproc)
            call("exchange_keys", ct, at=ctrl)
            call("await", token, at=coproc)
            call("establish_channel", co, "rdma", at=coproc)
            call("establish_channel", ct, "rdma", at=ctrl)
            call("set_coprocessor_fn", co, fn, at=coproc)
            call("set_message_sizes", ct, 0, 8, 8, at=ctrl)  # a stream has no rounds to size
            call("start", co, at=coproc)
            call("start", ct, at=ctrl)

            # starts the source and returns; the stream runs until the controller is stopped
            status, _, _ = call("start_benchmark", ct, 1, 0, 0, 8, at=ctrl, out_bytes=(8, 8))
            return status, ct, co

        @qjit
        def close_stream(ct, co):
            """Stop the source first, so the coprocessor counts every frame sent, then itself."""
            call("stop", ct, at=ctrl)
            call("stop", co, at=coproc)
            call("destroy", co, at=coproc)
            call("destroy", ct, at=ctrl)

        status, ct, co = open_stream()
        if int(status) != 0:
            close_stream(ct, co)
            raise SystemExit(f"the controller could not start the stream: status {int(status)}")
        t0 = time.perf_counter()
        print("streaming: watch it with stream_view.py on the server; "
              + (f"stops after {args.seconds:g} s" if args.seconds > 0 else "Ctrl-C stops it"),
              flush=True)
        try:
            while args.seconds <= 0 or time.perf_counter() - t0 < args.seconds:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        close_stream(ct, co)
        print(f"stopped after {time.perf_counter() - t0:.1f} s; the coprocessor's log has the "
              "frame count")


if __name__ == "__main__":
    main()
