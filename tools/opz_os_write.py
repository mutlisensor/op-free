#!/usr/bin/env python3
"""opz_os_write — write an OS image and its CRC to an OP-Z in update mode, as `/yaffs2/os.ldr` and `/yaffs2/os.crc32`.

    opz_os_write.py frames LDR CRC32           # check the two files, print the frames; opens no port
    opz_os_write.py write  LDR CRC32 [--port P] [--dry-run] [--out-dir D]

WHAT `write` DOES
  1. Offline: LDR must be one boot stream whose last FINAL block ends at the file's last byte; CRC32 must hold
     exactly the decimal CRC-32 of LDR, digits only, no newline (as `opz.crc32` in an update). Otherwise it stops.
  2. Pings twice as opz_os_read does (no confirmation is asked; step 1 is the guard).
  3. Reads the installed os.ldr and os.crc32 (0x19) into <out-dir>/before/. A short read stops everything; a missing
     file is noted. A file that already holds the same bytes is not written again.
  4. Writes os.ldr (0x11), reads it back (0x19) and compares every byte; only then os.crc32, the same way.

THE UPLOAD, 0x11 [code, the device's bootloader: parser 0x11a025b0 states 15-19, handler 0x11a02932]
  C0 01 11 <len u32 BE> <size u32 BE> <name> 00 <data>, everything after C0 escaped.
  When the name's zero byte is in, the handler opens /yaffs2/<name> with "w+b", so the old file is gone from then
  on. It counts 4 + len(name) + 1, then one per data byte, and finishes when the count reaches <len>, so <len> must
  be exactly that sum. <size> is parsed but not used; the tool puts len(data) there.
  Data is buffered and written in 2,048-byte pieces. After each full piece the OP-Z sends type 0x12 (empty); after
  the last byte it closes and syncs the file and sends type 0x13 with 01 00. It never reports a failed write, hence
  the read-back. The tool sends one piece and waits for its reply before the next.

SAFETY:
  Device.send() passes only opz_os_read's ping and its 0x19 reads of os.ldr and os.crc32. send_upload() builds the
  0x11 header itself, only for a name in WRITE_NAMES. Data pieces are escaped one by one, so no C0 (the start of a
  new frame) can reach the port inside them; send_piece() checks that again. After any failure nothing more is sent.

The backup goes to a git-ignored folder (default dumps/os-write-<UTC time>/ in the repository). Needs pyserial
(`python3 -m pip install pyserial`) except for `frames` and --dry-run.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import sys
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opz_boot_read as boot  # noqa: E402
import opz_os_read as osr  # noqa: E402

ROOT = osr.ROOT
TYPE_UPLOAD, REPLY_PIECE, REPLY_DONE = 0x11, 0x12, 0x13
DONE_PAYLOAD = b'\x01\x00'      # 1 = file upload (0x10 answers 00 00, 0x31 answers 02 00)
PIECE = 0x800
PIECE_TIMEOUT, DONE_TIMEOUT = 5.0, 10.0
WRITE_NAMES = ('os.ldr', 'os.crc32')    # in the order they are written
READ_FRAMES = frozenset((osr.PING, *(osr.READ[n] for n in WRITE_NAMES)))


def upload_header(name, size):
    if name not in WRITE_NAMES:
        raise ValueError(f'REFUSED: 0x11 name {name!r} is not one of {WRITE_NAMES}')
    payload = size.to_bytes(4, 'big') + name.encode('ascii') + b'\x00'
    body = bytes((osr.ROUTING_HOST, TYPE_UPLOAD)) + (len(payload) + size).to_bytes(4, 'big') + payload
    return bytes((osr.START,)) + osr.escape(body)


def pieces(data):
    """The data in 2,048-byte pieces, each escaped on its own; one empty piece for empty data."""
    return [osr.escape(data[i:i + PIECE]) for i in range(0, len(data), PIECE)] or [b'']


def check_files(image, crc_text):
    """Returns (problems, report lines). Any problem means nothing is written."""
    end, blocks, apps, problems, _ = boot.walk(image)
    problems = [f'LDR: {p}' for p in problems]
    if end is not None and end != len(image):
        problems.append(f'LDR: the boot stream ends at 0x{end:x}, {len(image) - end} bytes before the end of the file')
    want = str(zlib.crc32(image)).encode('ascii')
    if crc_text != want:
        problems.append(f'CRC32: holds {crc_text[:24]!r}; it must be exactly {want!r}, the decimal CRC-32 of the '
                        f'LDR with no newline')
    same = osr.check('os.ldr', image)[0]
    lines = [f'LDR:   size {len(image)}  crc32 {zlib.crc32(image)}  sha256 {hashlib.sha256(image).hexdigest()}',
             f'       {blocks} blocks in {apps} application(s); '
             f'{"1.2.45" if same else "NOT 1.2.45"}\'s opz.ldr',
             f'CRC32: {crc_text[:24]!r}']
    return problems, lines


class Device(osr.Device):
    """opz_os_read's device, limited to ping and the two reads, plus the 0x11 upload."""

    def send(self, frame):
        if frame not in READ_FRAMES:
            raise ValueError(f'REFUSED: {frame.hex(" ")} is not an allowed frame')
        super().send(frame)

    def send_upload(self, name, size):
        header = upload_header(name, size)
        self.out(f'  >> {header.hex(" ")}')
        self._write(header)

    def send_piece(self, piece):
        if osr.START in piece:
            raise ValueError('REFUSED: a data piece holds an unescaped C0')
        self._write(piece)

    def _write(self, data):
        if not self.dry_run:
            self.port.write(data)
            self.port.flush()

    def wait(self, types, timeout):
        """Read until a frame of one of types arrives. Returns (type, payload, log lines); type None on timeout."""
        logs, start = [], time.monotonic()
        while time.monotonic() - start <= timeout:
            self.reader.feed(self.port.read(self.port.in_waiting or 1))
            frames = self.reader.take()
            for i, (r, t, p) in enumerate(frames):
                if t == osr.TYPE_LOG:
                    logs.append(p.split(b'\x00', 1)[0].decode('utf-8', 'replace'))
                elif r == osr.ROUTING_DEV and t in types:
                    self.reader.frames = frames[i + 1:] + self.reader.frames
                    return t, p, logs
                else:
                    self.out(f'  << ignored frame r=0x{r:02x} type=0x{t:02x} len={len(p)}')
        return None, None, logs


def out_dir(args):
    d = Path(args.out_dir) if args.out_dir else \
        ROOT / 'dumps' / f'os-write-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}'
    d.mkdir(parents=True, exist_ok=True)
    return d


def stopped(name, before):
    return (f'Nothing more was sent. /yaffs2/{name} may now be incomplete. Switch the OP-Z off, start it in update '
            f'mode again (hold SCREEN) and run this tool again: with the same files, or with the backup in {before} '
            f'to put back what was there. The official update file restores it too.')


def read_file(dev, name):
    """0x19. Returns the file, or None when it is missing (or on --dry-run). A short read stops the tool."""
    payload, logs, got = dev.request(osr.READ[name], osr.TYPE_READ_FILE, progress=name == 'os.ldr')
    osr.show_logs(dev, logs)
    if payload is None and got:
        raise SystemExit(f'short read of /yaffs2/{name}: {got} bytes, then silence')
    return payload


def upload(dev, name, data, before):
    ps = pieces(data)
    dev.out(f'0x11 write /yaffs2/{name}: {len(data)} bytes in {len(ps)} piece(s)')
    dev.drain()
    dev.send_upload(name, len(data))
    if dev.dry_run:
        dev.out(f'  >> … {len(ps)} escaped data piece(s), {sum(map(len, ps))} bytes')
        return
    for i, piece in enumerate(ps, 1):
        dev.send_piece(piece)
        want = REPLY_DONE if i == len(ps) else REPLY_PIECE
        t, p, logs = dev.wait((REPLY_PIECE, REPLY_DONE), DONE_TIMEOUT if want == REPLY_DONE else PIECE_TIMEOUT)
        if name == 'os.ldr':
            print(f'\r  {min(i * PIECE, len(data))} / {len(data)} bytes', end='', flush=True)
        if t != want:
            print()
            osr.show_logs(dev, logs)
            got = 'no reply' if t is None else f'reply type 0x{t:02x}'
            raise SystemExit(f'0x11 {name}, piece {i} of {len(ps)}: {got}, expected 0x{want:02x}. '
                             + stopped(name, before))
        osr.show_logs(dev, logs)
    if name == 'os.ldr':
        print()
    if p != DONE_PAYLOAD:
        dev.out(f'  note: the 0x13 reply holds {p.hex(" ")}, expected {DONE_PAYLOAD.hex(" ")}')


def cmd_write(dev, args, files):
    before = None if dev.dry_run else out_dir(args) / 'before'
    osr.start(dev)
    installed = {}
    for name in WRITE_NAMES:
        dev.out(f'0x19 read the installed /yaffs2/{name} (backup)')
        installed[name] = read_file(dev, name)
        if dev.dry_run:
            continue
        if installed[name] is None:
            dev.out(f'  /yaffs2/{name} is missing: nothing to back up')
            continue
        before.mkdir(parents=True, exist_ok=True)
        (before / name).write_bytes(installed[name])
        dev.out(f'  {len(installed[name])} bytes, sha256 {hashlib.sha256(installed[name]).hexdigest()}; '
                f'saved {before / name}')
    for name in WRITE_NAMES:
        if installed[name] == files[name]:
            dev.out(f'/yaffs2/{name} already holds these bytes: not written')
            continue
        upload(dev, name, files[name], before)
        dev.out(f'0x19 read back /yaffs2/{name}')
        back = read_file(dev, name)
        if dev.dry_run:
            continue
        if back != files[name]:
            got = 'no reply' if back is None else \
                f'{len(back)} bytes, sha256 {hashlib.sha256(back).hexdigest()}'
            raise SystemExit(f'read-back of /yaffs2/{name} differs from what was sent ({got}). ' + stopped(name, before))
        dev.out(f'  read back: identical ({len(back)} bytes)')
    if dev.dry_run:
        return 0
    dev.out('Done: both files written and read back. Switch the OP-Z off with its switch, then on normally.')
    if before.exists():
        dev.out(f'If it does not start: update mode (hold SCREEN), then\n'
                f'  python3 tools/opz_os_write.py write {before / "os.ldr"} {before / "os.crc32"}')
    return 0


def cmd_frames(files):
    print('Every frame opz_os_write can send (nothing else passes Device.send and send_upload):')
    print(f'  {"ping":16s} {osr.PING.hex(" ")}')
    for name in WRITE_NAMES:
        print(f'  {f"read {name}":16s} {osr.READ[name].hex(" ")}')
    for name in WRITE_NAMES:
        ps = pieces(files[name])
        print(f'  {f"write {name}":16s} {upload_header(name, len(files[name])).hex(" ")}')
        print(f'  {"":16s} then {len(files[name])} data bytes in {len(ps)} escaped piece(s), {sum(map(len, ps))} bytes')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    for c in ('frames', 'write'):
        p = sub.add_parser(c)
        p.add_argument('ldr', help='the OS image, written as /yaffs2/os.ldr')
        p.add_argument('crc32', help='its decimal CRC-32, written as /yaffs2/os.crc32')
        if c == 'write':
            p.add_argument('--port')
            p.add_argument('--dry-run', action='store_true')
            p.add_argument('--out-dir')
    args = ap.parse_args(argv)
    files = {'os.ldr': Path(args.ldr).read_bytes(), 'os.crc32': Path(args.crc32).read_bytes()}
    problems, lines = check_files(files['os.ldr'], files['os.crc32'])
    print('\n'.join(lines))
    if problems:
        print('\n'.join(f'PROBLEM: {p}' for p in problems))
        raise SystemExit('nothing sent')
    if args.cmd == 'frames':
        cmd_frames(files)
        return 0
    dev = Device(None if args.dry_run else (args.port or boot.find_port()), dry_run=args.dry_run)
    try:
        return cmd_write(dev, args, files)
    finally:
        dev.close()


if __name__ == '__main__':
    sys.exit(main())
