#!/usr/bin/env python3
"""opz_boot_read — read the main bootloader (`bootloader.ldr`) off an OP-Z's SPI flash in update mode.

The bootloader is not a yaffs2 file, so `opz_os_read.py` (command 0x19) cannot reach it. It sits in SPI flash
from 0x10000, in a region erased up to 0x50000 (research/OPZ_FIRMWARE_MAP.md §2). The console's command 0x17
reads `length` bytes of SPI flash from `offset` and answers with one frame of type 0x18 (research/update-console.md
§2–§3; the frame form proven by the October dump, `dumps/probe.log`).

    opz_boot_read.py frames                    # print the frames this tool can send; opens no port
    opz_boot_read.py ping  [--port P] [--dry-run]
    opz_boot_read.py read  [--port P] [--dry-run] [--out-dir D]
    opz_boot_read.py check FILE                # walk a saved dump or bootloader.ldr offline; opens no port

SAFETY (SAFETY.md rule 1: the console is a root shell; 0x10 and 0x14 write or format the SPI flash, 0x15 formats
the NAND on its header alone)
  The tool can send exactly the frames in ALLOWED_FRAMES, built once at import from fixed parts:
    C0 01 00 00000000                          ping
    C0 01 17 00000008 <offset> <CHUNK>         read CHUNK bytes of SPI flash, for every offset from REGION_START
                                               to REGION_END in steps of CHUNK (offset and length u32 BE)
  `encode()` refuses any type outside ALLOWED_TYPES and any 0x17 read that is not one aligned CHUNK inside the
  region; `Device.send()` refuses any byte string that is not one of ALLOWED_FRAMES. Nothing typed on the command
  line reaches a frame. Neither command writes to flash [code, update-console.md §3].
  CHUNK is 256 bytes, the size of the pieces the bootloader sends replies in. How large a single 0x17 read may be
  was not read from the handler, so the tool stays small and reads the region in 1,024 requests.

REPLIES
  As for opz_os_read.py: C0 1E <type+1> <len u32 BE> <payload>, header and payload escaped, log lines as type 0x04.
  Each 0x18 reply must carry exactly CHUNK bytes; a missing or short reply stops the read and nothing is saved.

Output goes to a git-ignored folder (default dumps/boot-read-<UTC time>/ in the repository): the raw region as
`spi-0x10000-0x50000.bin` and the boot stream cut at its last FINAL block as `bootloader.ldr`. Needs pyserial
(`python3 -m pip install pyserial`) except for `frames`, `check` and --dry-run.
"""

from __future__ import annotations

import argparse
import datetime
import glob
import hashlib
import re
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opz_os_read as osr  # noqa: E402
import opz_verify as ldr  # noqa: E402

ROOT = osr.ROOT
TYPE_PING, TYPE_READ_SPI = osr.TYPE_PING, 0x17
ALLOWED_TYPES = frozenset((TYPE_PING, TYPE_READ_SPI))
REPLY_TYPE = {TYPE_PING: 0x01, TYPE_READ_SPI: 0x18}
REGION_START, REGION_END = 0x10000, 0x50000
CHUNK = 0x100

# Bootloader 1.1.35, the one in the 1.2.45 update: build date [code]; size = the October dump's 257,596 plus the
# 48 bytes its main block grew by (research/update-console.md §6) [inferred; matched by the read of 2026-11-07]
EXPECTED = {'version': '1.1.35', 'size': 257644, 'build_date': 'Jan 26 2021'}
DATE_RE = re.compile(rb'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [ 0-3]\d (?:19|20)\d\d')


def encode(mtype, payload=b''):
    """C0, routing, type, u32 BE length, then everything after C0 escaped (as opz_os_read.encode)."""
    if mtype not in ALLOWED_TYPES:
        raise ValueError(f'REFUSED: type 0x{mtype:02x} is not one of {sorted(ALLOWED_TYPES)}')
    if mtype == TYPE_READ_SPI:
        if len(payload) != 8:
            raise ValueError(f'REFUSED: 0x17 payload {payload!r} is not offset + length')
        offset, length = int.from_bytes(payload[:4], 'big'), int.from_bytes(payload[4:], 'big')
        if length != CHUNK or offset % CHUNK or not REGION_START <= offset < REGION_END:
            raise ValueError(f'REFUSED: 0x17 read 0x{offset:x}+0x{length:x}; only aligned 0x{CHUNK:x}-byte reads '
                             f'in 0x{REGION_START:x}–0x{REGION_END:x}')
    elif payload:
        raise ValueError(f'REFUSED: type 0x{mtype:02x} takes no payload')
    body = bytes((osr.ROUTING_HOST, mtype)) + len(payload).to_bytes(4, 'big') + payload
    return bytes((osr.START,)) + osr.escape(body)


def spi_frame(offset):
    return encode(TYPE_READ_SPI, offset.to_bytes(4, 'big') + CHUNK.to_bytes(4, 'big'))


PING = encode(TYPE_PING)
READ = {off: spi_frame(off) for off in range(REGION_START, REGION_END, CHUNK)}
ALLOWED_FRAMES = frozenset((PING, *READ.values()))
assert PING == osr.PING


class Device(osr.Device):
    """opz_os_read's device with this tool's allowlist and reply types."""

    def send(self, frame, echo=True):
        if frame not in ALLOWED_FRAMES:
            raise ValueError(f'REFUSED: {frame.hex(" ")} is not an allowed frame')
        if echo:
            self.out(f'  >> {frame.hex(" ")}')
        if not self.dry_run:
            self.port.write(frame)
            self.port.flush()

    def request(self, frame, mtype, first_timeout=5.0, idle_timeout=3.0, progress=False, echo=True):
        self.send(frame, echo)
        if self.dry_run:
            return None, [], 0
        return self.collect(REPLY_TYPE[mtype], first_timeout, idle_timeout, progress)


def find_port():
    ports = sorted(glob.glob('/dev/cu.usbmodem*') + glob.glob('/dev/ttyACM*'))
    if len(ports) != 1:
        raise SystemExit(f'expected exactly one /dev/cu.usbmodem* or /dev/ttyACM* port, found {ports}; pass --port')
    return ports[0]


def is_header(raw):
    if len(raw) < ldr.HEADER_SIZE or raw[3] != ldr.MARKER:
        return False
    x = 0
    for b in raw[:ldr.HEADER_SIZE]:
        x ^= b
    return x == 0


def walk(data):
    """Walk a BF70x boot stream of one or more applications, each opened by a FIRST block and closed by a FINAL
    one. Returns (end offset or None, block count, application count, problems, notes)."""
    off, blocks, apps, problems, notes = 0, 0, 0, [], []
    app_start = first_arg = None
    while True:
        raw = data[off:off + ldr.HEADER_SIZE]
        if not is_header(raw):
            problems.append(f'no valid block header at 0x{off:x}' if raw else f'stream runs past the data at 0x{off:x}')
            return None, blocks, apps, problems, notes
        flags, _, _, _, count, argument = ldr.HEADER.unpack(raw)
        if flags & ldr.BFLAG_FIRST:
            apps, app_start, first_arg = apps + 1, off, argument
        if flags & ldr.BFLAG_FINAL and app_start is not None and off - app_start != first_arg:
            notes.append(f'application {apps}: FIRST argument 0x{first_arg:x}, FINAL at +0x{off - app_start:x}')
        off += ldr.HEADER_SIZE + (0 if flags & ldr.BFLAG_FILL else count)
        blocks += 1
        if off > len(data):
            problems.append(f'block {blocks - 1} runs past the data (to 0x{off:x})')
            return None, blocks, apps, problems, notes
        if flags & ldr.BFLAG_FINAL:
            nxt = data[off:off + ldr.HEADER_SIZE]
            if is_header(nxt) and ldr.HEADER.unpack(nxt)[0] & ldr.BFLAG_FIRST:
                continue
            return off, blocks, apps, problems, notes


def report(data):
    """Describe a raw region or a bootloader.ldr. Returns (stream bytes or None, report lines)."""
    end, blocks, apps, problems, notes = walk(data)
    lines = [f'{blocks} blocks in {apps} application(s)' + (f', stream ends at 0x{end:x}' if end else '')]
    lines += [f'PROBLEM: {p}' for p in problems] + [f'note: {n}' for n in notes]
    if end is None:
        return None, lines
    stream, tail = data[:end], data[end:].rstrip(b'\xff')
    if tail:
        lines.append(f'note: {len(tail)} bytes after the stream are not erased (0xFF)')
    dates = sorted({m.group().decode() for m in DATE_RE.finditer(stream)})
    lines.append(f'bootloader.ldr: size {len(stream)}  crc32 0x{zlib.crc32(stream):08X}  '
                 f'sha256 {hashlib.sha256(stream).hexdigest()}')
    lines.append(f'build dates in the stream: {", ".join(dates) or "none"}')
    same = len(stream) == EXPECTED['size'] and EXPECTED['build_date'] in dates
    lines.append(f'bootloader {EXPECTED["version"]}: size {EXPECTED["size"]}, built {EXPECTED["build_date"]} -> '
                 f'{"SAME" if same else "DIFFERENT"}')
    return stream, lines


def out_dir(args):
    d = Path(args.out_dir) if args.out_dir else \
        ROOT / 'dumps' / f'boot-read-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}'
    d.mkdir(parents=True, exist_ok=True)
    return d


def cmd_ping(dev, args):
    osr.start(dev)


def cmd_read(dev, args):
    osr.start(dev)
    dev.out(f'0x17 read SPI flash 0x{REGION_START:x}–0x{REGION_END:x} in 0x{CHUNK:x}-byte pieces')
    if dev.dry_run:
        dev.send(READ[REGION_START])
        dev.out(f'  ... {len(READ) - 2} more ...')
        dev.send(READ[REGION_END - CHUNK])
        return 0
    region = bytearray()
    for off in range(REGION_START, REGION_END, CHUNK):
        payload, logs, _ = dev.request(READ[off], TYPE_READ_SPI, first_timeout=2.0, idle_timeout=1.0, echo=False)
        osr.show_logs(dev, logs)
        if payload is None or len(payload) != CHUNK:
            got = 'no reply' if payload is None else f'{len(payload)} bytes'
            raise SystemExit(f'\n0x17 at 0x{off:x}: {got}; stopped, nothing saved. Read once more before judging')
        region += payload
        print(f'\r  0x{off + CHUNK:05x} / 0x{REGION_END:05x}', end='', flush=True)
    print()
    d = out_dir(args)
    raw_path = d / f'spi-0x{REGION_START:x}-0x{REGION_END:x}.bin'
    raw_path.write_bytes(region)
    dev.out(f'region: {len(region)} bytes, sha256 {hashlib.sha256(region).hexdigest()}; saved {raw_path}')
    stream, lines = report(bytes(region))
    for line in lines:
        dev.out(line)
    if stream is None:
        dev.out('no clean boot stream in the region: bootloader.ldr not written (the raw region is saved)')
        return 1
    path = d / 'bootloader.ldr'
    path.write_bytes(stream)
    dev.out(f'saved {path}')
    return 0


def cmd_check(args):
    stream, lines = report(Path(args.file).read_bytes())
    print('\n'.join(lines))
    return 0 if stream is not None else 1


def cmd_frames(args):
    print('Every frame opz_boot_read can send (nothing else passes Device.send):')
    print(f'  {"ping":14s} {PING.hex(" ")}')
    for off in (REGION_START, REGION_START + CHUNK, REGION_END - CHUNK):
        print(f'  {f"read 0x{off:05x}":14s} {READ[off].hex(" ")}')
    print(f'  ({len(READ)} reads in all: every 0x{CHUNK:x} from 0x{REGION_START:x} to 0x{REGION_END - CHUNK:x})')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('frames')
    sub.add_parser('check').add_argument('file')
    for c in ('ping', 'read'):
        p = sub.add_parser(c)
        p.add_argument('--port')
        p.add_argument('--dry-run', action='store_true')
        p.add_argument('--out-dir')
    args = ap.parse_args(argv)
    if args.cmd == 'frames':
        cmd_frames(args)
        return 0
    if args.cmd == 'check':
        return cmd_check(args)
    dev = Device(None if args.dry_run else (args.port or find_port()), dry_run=args.dry_run)
    try:
        return {'ping': cmd_ping, 'read': cmd_read}[args.cmd](dev, args) or 0
    finally:
        dev.close()


if __name__ == '__main__':
    sys.exit(main())
