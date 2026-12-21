#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial>=3.5"]
# ///
"""Receive and print CAN frames from the project's SLCAN bridge.

Examples:
    ./can-monitor.py
    ./can-monitor.py --port /dev/ttyACM1 --baud 1000000 --bitrate 250000

The bridge's serial link runs at 1 Mbaud by default. The CAN channel opens in
normal mode and acknowledges frames by default; use `--no-ack` for listen-only.
The script does not transmit CAN frames.
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import datetime

import serial

BITRATES = {
    10_000: 0,
    20_000: 1,
    50_000: 2,
    100_000: 3,
    125_000: 4,
    250_000: 5,
    500_000: 6,
    800_000: 7,
    1_000_000: 8,
}
DATA_BITRATES = {
    500_000: 0,
    1_000_000: 1,
    2_000_000: 2,
    3_000_000: 3,
    4_000_000: 4,
    5_000_000: 5,
}
FD_DLC_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
FRAME_PREFIXES = b"tTrRdDbB"


@dataclass(frozen=True)
class Frame:
    identifier: int
    id_width: int
    dlc: int
    payload: bytes
    remote: bool


def read_record(port: serial.Serial, deadline: float | None = None) -> bytes | None:
    """Read one CR-terminated SLCAN record; BEL is returned as None."""
    record = bytearray()
    while deadline is None or time.monotonic() < deadline:
        char = port.read(1)
        if not char:
            continue
        if char == b"\a":
            if record:
                raise RuntimeError("BEL received inside an SLCAN record")
            return None
        if char == b"\r":
            return bytes(record)
        if char == b"\n" and not record:
            continue
        record.extend(char)
    raise TimeoutError("timed out waiting for an SLCAN response")


def send_command(port: serial.Serial, command: str, *, allow_nack: bool = False) -> bool:
    port.write(command.encode("ascii") + b"\r")
    port.flush()
    deadline = time.monotonic() + 2.0
    while True:
        record = read_record(port, deadline)
        if record is None:
            if allow_nack:
                return False
            raise RuntimeError(f"adapter rejected SLCAN command {command!r}")
        if not record:
            return True
        if record and record[0] in FRAME_PREFIXES:
            # Frames can be interleaved with command responses by the bridge.
            continue
        raise RuntimeError(f"unexpected SLCAN response to {command!r}: {record!r}")


def parse_frame(record: bytes) -> Frame:
    try:
        text = record.decode("ascii")
        prefix = text[0]
        if prefix not in "tTrRdDbB":
            raise ValueError("unknown frame type")
        id_width = 8 if prefix.isupper() else 3
        header_end = 1 + id_width + 1
        identifier = int(text[1 : 1 + id_width], 16)
        dlc = int(text[1 + id_width], 16)
        remote = prefix.lower() == "r"
        is_fd = prefix.lower() in ("d", "b")
        if (is_fd and dlc > 15) or (not is_fd and dlc > 8):
            raise ValueError("DLC is out of range for frame type")
        payload_length = 0 if remote else (FD_DLC_LENGTHS[dlc] if is_fd else dlc)
        if len(text) != header_end + payload_length * 2:
            raise ValueError("record length does not match DLC")
        payload = bytes.fromhex(text[header_end:])
    except (IndexError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"malformed SLCAN frame {record!r}: {exc}") from exc
    return Frame(identifier, id_width, dlc, payload, remote)


def format_frame(frame: Frame) -> str:
    timestamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    address = f"0x{frame.identifier:0{frame.id_width}X}"
    if frame.remote:
        payload = f"<RTR DLC={frame.dlc}>"
    else:
        payload = " ".join(f"{byte:02X}" for byte in frame.payload) or "-"
    return f"{timestamp}  {address}  {payload}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--port", default="/dev/ttyACM0", help="SLCAN serial port (default: %(default)s)"
    )
    parser.add_argument(
        "--baud", type=int, default=1_000_000, help="serial link baud rate (default: %(default)s)"
    )
    parser.add_argument(
        "--bitrate",
        type=int,
        choices=BITRATES,
        default=500_000,
        help="CAN nominal bitrate in bit/s; 500000 uses the firmware's 87.5%% sample point "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--data-bitrate",
        type=int,
        choices=DATA_BITRATES,
        default=2_000_000,
        help="CAN FD data-phase bitrate in bit/s (default: %(default)s)",
    )
    parser.add_argument(
        "--ack",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="acknowledge received frames; --no-ack enables listen-only (default: %(default)s)",
    )
    args = parser.parse_args()

    port = None
    channel_open = False
    try:
        port = serial.Serial(args.port, baudrate=args.baud, timeout=0.1, write_timeout=1.0)
        port.reset_input_buffer()

        # C succeeds when a channel was open; BEL is expected if it was already closed.
        send_command(port, "C", allow_nack=True)
        send_command(port, f"S{BITRATES[args.bitrate]}")
        send_command(port, f"Y{DATA_BITRATES[args.data_bitrate]}")
        send_command(port, "Z0")
        channel_open = True
        mode_command = "O" if args.ack else "L"
        send_command(port, mode_command)

        sample_point = (
            "87.5% sample point"
            if args.bitrate == 500_000
            else "firmware-selected sample point"
        )
        can_mode = "ACK enabled" if args.ack else "listen-only, no ACK"
        print(
            f"Listening on {args.port}: nominal {args.bitrate} bit/s, "
            f"FD data {args.data_bitrate} bit/s, {sample_point}, {can_mode}; Ctrl-C to stop",
            flush=True,
        )
        while True:
            record = read_record(port)
            if record is None:
                print("adapter returned BEL while listening", file=sys.stderr)
                continue
            if not record:
                continue
            try:
                print(format_frame(parse_frame(record)), flush=True)
            except ValueError as exc:
                print(exc, file=sys.stderr)
    except KeyboardInterrupt:
        return 0
    except (serial.SerialException, OSError, RuntimeError, TimeoutError) as exc:
        print(f"can-monitor: {exc}", file=sys.stderr)
        return 2
    finally:
        if port is not None:
            if channel_open:
                try:
                    send_command(port, "C", allow_nack=True)
                except (serial.SerialException, OSError, RuntimeError, TimeoutError):
                    pass
            port.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
