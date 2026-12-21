#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial>=3.5"]
# ///
"""Receive and print CAN frames from the project's SLCAN bridge.

Examples:
    ./can-monitor.py
    ./can-monitor.py --port /dev/ttyACM1 --baud 1000000 --bitrate 250000
    ./can-monitor.py --ack

The bridge's serial link runs at 1 Mbaud by default. The CAN channel opens
listen-only by default: the board sends no ACKs and no error frames, so a wrong
--bitrate cannot disturb the bus. Use --ack to open it in normal mode when the
board must acknowledge frames, e.g. when it is the only other node on the bus;
otherwise the sender retransmits every frame and each retry is printed again.
The script does not transmit CAN frames.

Each output line shows:
    host time    when the frame's serial bytes reached the host
    board time   firmware receive timestamp in seconds; wraps at 60 s
    type         CAN, RTR (classic remote), FD, or FD+BRS (bit-rate switch)
    identifier   3 hex digits standard, 8 hex digits extended
    [n]          payload length in bytes; the requested length for RTR
    payload      data bytes in hex

The board keeps its settings in RAM and has no command to read them back. The
script leaves the nominal and data bit rates at the values given here and, on
exit, closes the channel and turns receive timestamps off, as after a reset.
"""

from __future__ import annotations

import argparse
import re
import signal
import sys
import time
from collections import deque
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
FRAME_RECORD = re.compile(rb"[tTrRdDbB][0-9A-F]+")
TIMESTAMP_DIGITS = 4
RESPONSE_TIMEOUT = 2.0


@dataclass(frozen=True)
class Frame:
    identifier: int
    extended: bool
    dlc: int
    payload: bytes
    remote: bool
    fd: bool
    brs: bool
    timestamp_ms: int


class SlcanStream:
    """Splits the serial byte stream into records: one per CR-terminated line,
    and None for each BEL."""

    def __init__(self, port: serial.Serial):
        self.port = port
        self._partial = b""  # bytes after the last CR
        self._records: deque[tuple[datetime, bytes | None]] = deque()

    def read(self, deadline: float | None = None) -> tuple[datetime, bytes | None]:
        """Next record and the host time its serial bytes arrived."""
        while not self._records:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for an SLCAN response")
            chunk = self.port.read(self.port.in_waiting or 1)
            if chunk:
                self._split(chunk, datetime.now().astimezone())
        return self._records.popleft()

    def _split(self, chunk: bytes, arrival: datetime) -> None:
        *lines, partial = (self._partial + chunk).split(b"\r")
        for line in lines:
            self._records.append((arrival, self._take_bells(line, arrival)))
        self._partial = self._take_bells(partial, arrival)

    def _take_bells(self, data: bytes, arrival: datetime) -> bytes:
        """Queue a record for each BEL in data; return the bytes after the last one.

        The firmware sends BEL only between lines, so text before a BEL is a line
        whose CR was lost; it is queued as a record of its own."""
        if b"\a" not in data:
            return data
        *before, after = data.split(b"\a")
        for fragment in before:
            if fragment:
                self._records.append((arrival, fragment))
            self._records.append((arrival, None))
        return after

    def sync(self) -> None:
        """Align to record boundaries by discarding everything up to the reply to `V`.

        Pending input can start inside a frame line when the channel was left open,
        or after an interrupted read. `V` works in every state, and its reply cannot
        be mistaken for a frame, a fragment of one, or another command's reply."""
        self.port.reset_input_buffer()
        self._partial = b""
        self._records.clear()
        self.port.write(b"V\r")
        deadline = time.monotonic() + RESPONSE_TIMEOUT
        while True:
            _, record = self.read(deadline)
            if record is not None and record.startswith(b"V"):
                return

    def command(self, command: str, *, allow_nack: bool = False) -> bool:
        """Send a command and wait for its reply: True on success, False on BEL if
        allow_nack. Frames received meanwhile are discarded."""
        self.port.write(command.encode("ascii") + b"\r")
        self.port.flush()
        deadline = time.monotonic() + RESPONSE_TIMEOUT
        while True:
            _, record = self.read(deadline)
            if record is None:
                if allow_nack:
                    return False
                raise RuntimeError(f"adapter rejected SLCAN command {command!r}")
            if not record:
                return True
            if record[0] not in FRAME_PREFIXES:
                raise RuntimeError(f"unexpected SLCAN response to {command!r}: {record!r}")


def parse_frame(record: bytes) -> Frame:
    """Parse a received-frame record that ends in a timestamp (`Z1`)."""
    try:
        if not FRAME_RECORD.fullmatch(record):
            raise ValueError("unknown frame type or non-hex characters")
        text = record.decode("ascii")
        prefix = text[0]
        extended = prefix.isupper()
        remote = prefix in "rR"
        fd = prefix in "dDbB"
        id_end = 1 + (8 if extended else 3)
        if len(text) <= id_end:
            raise ValueError("record is too short")
        dlc = int(text[id_end], 16)
        if dlc > (15 if fd else 8):
            raise ValueError("DLC is out of range for frame type")
        data_end = id_end + 1 + (0 if remote else 2 * FD_DLC_LENGTHS[dlc])
        if len(text) != data_end + TIMESTAMP_DIGITS:
            raise ValueError("record length does not match DLC and timestamp")
    except ValueError as exc:
        raise ValueError(f"malformed SLCAN frame {record!r}: {exc}") from exc
    return Frame(
        identifier=int(text[1:id_end], 16),
        extended=extended,
        dlc=dlc,
        payload=bytes.fromhex(text[id_end + 1 : data_end]),
        remote=remote,
        fd=fd,
        brs=prefix in "bB",
        timestamp_ms=int(text[data_end:], 16),
    )


def format_frame(arrival: datetime, frame: Frame) -> str:
    host_time = arrival.isoformat(timespec="milliseconds")
    board_time = f"{frame.timestamp_ms / 1000:6.3f}"
    if frame.brs:
        kind = "FD+BRS"
    elif frame.fd:
        kind = "FD"
    elif frame.remote:
        kind = "RTR"
    else:
        kind = "CAN"
    address = f"{frame.identifier:08X}" if frame.extended else f"{frame.identifier:03X}"
    length = frame.dlc if frame.remote else len(frame.payload)
    payload = frame.payload.hex(" ").upper()
    return f"{host_time}  {board_time}  {kind:<6}  0x{address:<8}  [{length:2}]  {payload}".rstrip()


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
        default=False,
        help="open in normal mode and acknowledge received frames; the default "
        "--no-ack opens listen-only (default: %(default)s)",
    )
    args = parser.parse_args()

    port = None
    stream = None
    configured = False
    try:
        port = serial.Serial(args.port, baudrate=args.baud, timeout=0.1, write_timeout=1.0)
        stream = SlcanStream(port)
        stream.sync()

        # C succeeds when a channel was left open; BEL is expected if it was closed.
        stream.command("C", allow_nack=True)
        stream.command(f"S{BITRATES[args.bitrate]}")
        stream.command(f"Y{DATA_BITRATES[args.data_bitrate]}")
        configured = True
        stream.command("Z1")
        stream.command("O" if args.ack else "L")

        sample_point = (
            "87.5% sample point"
            if args.bitrate == 500_000
            else "firmware-selected sample point"
        )
        can_mode = "normal mode, ACK enabled" if args.ack else "listen-only, no ACK"
        print(
            f"Listening on {args.port}: nominal {args.bitrate} bit/s, "
            f"FD data {args.data_bitrate} bit/s, {sample_point}, {can_mode}; Ctrl-C to stop",
            flush=True,
        )
        while True:
            arrival, record = stream.read()
            if record is None:
                print("adapter returned BEL while listening", file=sys.stderr)
                continue
            if not record:
                continue
            try:
                print(format_frame(arrival, parse_frame(record)), flush=True)
            except ValueError as exc:
                print(exc, file=sys.stderr)
    except KeyboardInterrupt:
        return 0
    except (serial.SerialException, OSError, RuntimeError, TimeoutError) as exc:
        print(f"can-monitor: {exc}", file=sys.stderr)
        return 2
    finally:
        # A second Ctrl-C must not leave the channel open; each command times out.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if stream is not None and configured:
            try:
                # An interrupted read can leave the stream inside a line.
                stream.sync()
                stream.command("C", allow_nack=True)
                stream.command("Z0")
            except (serial.SerialException, OSError, RuntimeError, TimeoutError) as exc:
                print(f"can-monitor: could not close the CAN channel: {exc}", file=sys.stderr)
        if port is not None:
            port.close()


if __name__ == "__main__":
    sys.exit(main())
