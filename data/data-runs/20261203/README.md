# HSB on a GH200 and on an AMD EPYC with an MI210, 2026-12-03

The CPU echo and GPU echo traces with BL16 and CUQR frames, FEC off and RS-FEC, in `sw-for-loop`
and back-to-back `hw-for-loop`, 10^6 rounds each. The board runs hwhs-hsb in front of NVIDIA's
Holoscan Sensor Bridge from backline-vpk120 `v0.3.0`, engine at 320 MHz, with Catalyst `v0.16.0b3`.
Each file is the middle of three runs by median.

Files are named `<host>.<fec>.<frame>.<loop>.<coproc>.csv`, with `.b2b` before `.csv` for
`hw-for-loop`.

| Prefix | Coprocessor host | NIC |
|---|---|---|
| `gh200.` | GH200 (Grace CPU, H100 GPU), ConnectX-7 | PCIe relaxed ordering on; the GPU's request ring in GPU memory |
| `epyc.` | AMD EPYC 9275F, AMD Instinct MI210, ConnectX-7 | PCIe relaxed ordering off; the MI210 kernel leaves its replies to the host |

`fec-off.` and `rs-fec.` are the link's FEC, set the same on both ends. `bl16.` and `cuqr.` are the
frame (`bench.py --frame`).

Medians, µs:

| Host | Coprocessor | Frame | FEC off `sw` | FEC off `hw` | RS-FEC `sw` | RS-FEC `hw` |
|---|---|---|---:|---:|---:|---:|
| `gh200.` | cpu-echo | BL16 | 1.70 | 1.75 | 1.85 | 1.81 |
| `gh200.` | cpu-echo | CUQR | 1.76 | 1.71 | 1.88 | 1.81 |
| `gh200.` | gpu-echo | BL16 | 2.22 | 2.17 | 2.35 | 2.36 |
| `gh200.` | gpu-echo | CUQR | 2.21 | 2.19 | 2.33 | 2.31 |
| `epyc.` | cpu-echo | BL16 | 1.38 | 1.38 | 1.54 | 1.53 |
| `epyc.` | cpu-echo | CUQR | 1.39 | 1.42 | 1.51 | 1.53 |
| `epyc.` | gpu-echo | BL16 | 3.41 | 3.31 | 3.54 | 3.48 |
| `epyc.` | gpu-echo | CUQR | 5.79 | 6.51 | 5.96 | 6.47 |

The MI210's CUQR rounds are longer because the host relays each request to the kernel.

## Drawing the figures

From `data/`:

```bash
make 20261203
```

## Reproducing the dataset

On the coprocessor host, run [`config/rt_tune.sh`](../../../config/rt_tune.sh) first: it turns the
NIC's relaxed ordering on, or off on an AMD host. Set the link's FEC on both ends, with
`sudo mrmac-up -f off` or `-f rs` on the board and `sudo ethtool --set-fec <nic> encoding off` or
`rs` on the host. From `benchmarks/`, with `[vpk] bitstream = "hsb"` and `clk_mhz = 320` in the
machines file (`BACKLINE_MACHINES=config/machines.gh200.toml` for the GH200):

```bash
BOARD=petalinux@vpk120.example
for F in bl16 cuqr; do
  for C in cpu-echo gpu-echo; do
    ./bench.py --frame "$F" --ctrl hw-handshake-sw-loop --coproc "$C" --iters 1000000 \
      -o "<host>.<fec>.$F.sw-for-loop.$C.csv"
    ./bench.py --frame "$F" --ctrl hw-handshake-hw-loop --coproc "$C" --iters 1000000 \
      --pacer-freq 0 \
      --pacer-trace-out /tmp/rtt_trace.csv
    scp "$BOARD":/tmp/rtt_trace.csv "<host>.<fec>.$F.hw-for-loop.$C.b2b.csv"
  done
done
```
