#!/usr/bin/env python3
"""Send an APDU file to the device and timestamp every exchange.

Built to chase auto-lock during long APDU streams. Works with any app build;
the --diag options need a build with the `lockdiag` feature (INS 0x7F).

APDU file: one APDU per line, optionally prefixed by "=>" (the samples/apdu
format). Lines starting with "<=" or "#", and blank lines, are skipped.

Examples:
  tools/apdu_timed.py samples/apdu/tx_v3_ekubo_swap.dat --diag
  tools/apdu_timed.py samples/apdu/tx_v3_ekubo_swap.dat --diag --pause 10:15
  tools/apdu_timed.py samples/apdu/tx_v3_ekubo_swap.dat --tcp --csv run.csv
"""

import argparse
import csv
import sys
import time

from ledgercomm import Transport

SW_OK = 0x9000
SW_LOCKED = 0x5515

DIAG_RESET = bytes.fromhex("5A7F010000")
DIAG_DUMP = bytes.fromhex("5A7F000000")

ORIGINS = {0x01: "step", 0x02: "blind"}
UX_STATUS = {
    0x00: "CONTINUE",
    0xAA: "OK",
    0x55: "CANCEL",
    0xD6: "ERROR",
    0x97: "IGNORE",
    0x69: "REDRAW",
}


def load_apdus(path):
    apdus = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith(("#", "<=")):
                continue
            if line.startswith("=>"):
                line = line[2:].strip()
            apdus.append(bytes.fromhex(line))
    return apdus


def parse_pauses(specs):
    """'INDEX:SECONDS' -> {index: seconds}; pause happens before that APDU."""
    pauses = {}
    for spec in specs or []:
        idx, secs = spec.split(":")
        pauses[int(idx)] = float(secs)
    return pauses


def fmt_status(b):
    return f"{b:02X} {UX_STATUS.get(b, '?')}"


def decode_diag(data):
    if len(data) < 8:
        return f"  short diag reply: {data.hex()}"
    count = int.from_bytes(data[0:4], "big")
    delay = int.from_bytes(data[4:8], "big")
    lines = [f"  requests: {count}, delay_ms: {delay}"]
    entries = data[8:]
    for i in range(0, len(entries) - 3, 4):
        origin, seq, ret, status = entries[i : i + 4]
        lines.append(
            f"  seq {seq:3d}  {ORIGINS.get(origin, f'{origin:02X}'):5s}"
            f"  os_ux={fmt_status(ret):12s}  last_status={fmt_status(status)}"
        )
    return "\n".join(lines)


def diag_dump(transport):
    sw, data = transport.exchange_raw(DIAG_DUMP)
    if sw != SW_OK:
        print(f"diag dump failed: SW={sw:04X}")
        return
    print("Diag log (oldest first):")
    print(decode_diag(data))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file", help="APDU file")
    p.add_argument("--tcp", action="store_true", help="use Speculos (TCP) instead of USB HID")
    p.add_argument("--port", type=int, default=9999, help="Speculos APDU port (default 9999)")
    p.add_argument("--diag", action="store_true", help="clear the lockdiag log before, dump it after")
    p.add_argument(
        "--pause",
        action="append",
        metavar="INDEX:SECONDS",
        help="sleep before APDU #INDEX (0-based); repeatable",
    )
    p.add_argument("--keep-going", action="store_true", help="do not stop on an error SW")
    p.add_argument("--csv", metavar="PATH", help="also write the timings as CSV")
    args = p.parse_args()

    apdus = load_apdus(args.file)
    pauses = parse_pauses(args.pause)
    transport = Transport(interface="tcp" if args.tcp else "hid", port=args.port)

    rows = []
    locked = False
    try:
        if args.diag:
            sw, _ = transport.exchange_raw(DIAG_RESET)
            if sw != SW_OK:
                print(f"diag reset failed: SW={sw:04X} (build without `lockdiag`?)")
                return 1

        print(f"{len(apdus)} APDUs from {args.file}")
        print(f"{'#':>3} {'t_send':>9} {'since_prev':>10} {'rtt':>9}  {'SW':4}  ins/p1/p2  rlen")
        t0 = time.monotonic()
        prev_send = None
        for i, apdu in enumerate(apdus):
            if i in pauses:
                print(f"    -- pausing {pauses[i]:.1f} s before #{i}")
                time.sleep(pauses[i])

            t_send = time.monotonic()
            sw, rdata = transport.exchange_raw(apdu)
            t_recv = time.monotonic()

            since_prev = (t_send - prev_send) if prev_send is not None else 0.0
            prev_send = t_send
            row = {
                "index": i,
                "t_send_ms": round((t_send - t0) * 1000, 1),
                "since_prev_send_ms": round(since_prev * 1000, 1),
                "rtt_ms": round((t_recv - t_send) * 1000, 1),
                "sw": f"{sw:04X}",
                "ins": f"{apdu[1]:02X}",
                "p1": f"{apdu[2]:02X}",
                "p2": f"{apdu[3]:02X}",
                "rlen": len(rdata),
            }
            rows.append(row)
            print(
                f"{i:3d} {row['t_send_ms']:8.1f}ms {row['since_prev_send_ms']:8.1f}ms"
                f" {row['rtt_ms']:7.1f}ms  {row['sw']}  {row['ins']}/{row['p1']}/{row['p2']}  {row['rlen']}"
            )

            if sw == SW_LOCKED:
                locked = True
                print(f"!! device locked (5515) at #{i}, {row['t_send_ms'] / 1000:.1f} s after start")
                break
            if sw != SW_OK and not args.keep_going:
                print(f"!! stopping on SW={sw:04X}")
                break

        if rows:
            worst = max(rows, key=lambda r: r["since_prev_send_ms"])
            print(
                f"\ntotal {rows[-1]['t_send_ms'] / 1000:.1f} s, largest gap between sends:"
                f" {worst['since_prev_send_ms'] / 1000:.2f} s (before #{worst['index']})"
            )

        if args.diag:
            if locked:
                input("\nUnlock the device (PIN), reopen the app if needed, then press Enter...")
            diag_dump(transport)
    finally:
        transport.close()

    if args.csv and rows:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print(f"CSV written to {args.csv}")

    return 2 if locked else 0


if __name__ == "__main__":
    sys.exit(main())
