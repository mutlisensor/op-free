#!/usr/bin/env python3
"""opz_fwpatch — apply firmware-mod patch records to your own copy of the OP-Z OS image (`os.ldr`), offline.

    opz_fwpatch.py check IMAGE RECORD [RECORD ...] [--allow-draft]          # every check, writes nothing
    opz_fwpatch.py apply IMAGE RECORD [RECORD ...] [--allow-draft] [--out-dir D] [--force]

IMAGE is the OS as read off the OP-Z (`opz_os_read.py read os.ldr`) or `opz.ldr` from the decrypted update; both are
the same bytes. A RECORD is the JSON file of guides/propose-a-firmware-mod.md ("The patch format"); records live in
firmware-mods/patches/. Several records are applied in the order given.

WHAT IS CHECKED (every problem is listed; any problem means nothing is written)
  1. Each record's shape: the keys of the format and no others, addresses and offsets as 0x… hex strings, `expected`
     and `new` as hex bytes of the same, non-zero length, and different from each other.
  2. A record whose `status` starts with DRAFT is refused unless --allow-draft is given (a spare-unit trial only).
  3. The image is exactly each record's `source`: size, SHA-256 and CRC-32. So all records name the same firmware.
  4. The image is one boot stream of one application that ends at the file's last byte.
  5. Each edit lies inside one plain data block's payload (not a header, not across a block boundary; no FILL,
     IGNORE, INIT, CALLBACK, FIRST or FINAL block), its file offset maps to its `device_address` as
     target + (offset - payload start), and the image holds `expected` there.
  6. No byte is claimed by two edits, in one record or across records. Every edit is checked against the unmodified
     image, so the order of the records changes nothing but the order of the report.

WHAT `apply` WRITES, to D (default dumps/fwpatch-<UTC time>/; it must be outside any git checkout or git-ignored)
  os.ldr       the patched image; checked again after patching (same stream, nothing changed outside the edits)
  os.crc32     the plain zlib CRC-32 of the whole os.ldr in decimal, digits only, no newline (as `opz.crc32`)
  fwpatch.json what was applied: the input's and output's size, SHA-256 and CRC-32, each record's name, status and
               file SHA-256, and whether --allow-draft was used
  The pair is what `opz_os_write.py frames|write` takes. This tool never talks to an OP-Z.

Q-48: the bootloader accepts a changed os.ldr whose os.crc32 matches (proven 2026-12), and the official update
through the drive brings back the stock OS afterwards (proven 2026-12); still open: recovery after a deliberately bad
image on a spare unit (firmware-mods/README.md). Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import zlib
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opz_boot_read as boot  # noqa: E402
import opz_os_write as osw  # noqa: E402
import opz_verify as ldr  # noqa: E402
import opz_zfw as zfw  # noqa: E402

ROOT = boot.ROOT
RECORD_KEYS = ('name', 'status', 'description', 'source', 'edits', 'revert', 'risk')
SOURCE_KEYS = ('file', 'firmware', 'size', 'sha256', 'crc32')
EDIT_KEYS = ('what', 'device_address', 'file_offset', 'expected', 'new', 'evidence')
NOT_DATA = 0xFFF0       # block flags other than the DMA width (low four bits): a data block has none of them
HEX_INT = re.compile(r'0x[0-9a-fA-F]+')

Edit = namedtuple('Edit', 'record index offset address expected new')


def parse_bytes(value):
    if not isinstance(value, str):
        raise ValueError(f'{value!r} is not a hex string')
    return bytes.fromhex(re.sub(r'\s+', '', value))


def check_record(rec, label, allow_draft):
    """Returns (edits, problems, warnings) for one record's shape and status; the image is not looked at here."""
    if not isinstance(rec, dict):
        return [], [f'{label}: not a JSON object'], []
    problems, warnings = [], []
    problems += [f'{label}: missing key {k!r}' for k in RECORD_KEYS if k not in rec]
    problems += [f'{label}: unknown key {k!r}' for k in rec if k not in RECORD_KEYS]
    status = rec.get('status', '')
    if isinstance(status, str) and status.startswith('DRAFT'):
        if allow_draft:
            warnings.append(f'{label} is a DRAFT ({status}); applied only because of --allow-draft')
        else:
            problems.append(f'{label} is a DRAFT ({status}); refused without --allow-draft')
    src = rec.get('source')
    if not isinstance(src, dict):
        problems.append(f'{label}: source is not an object')
    else:
        problems += [f'{label}: source: missing key {k!r}' for k in SOURCE_KEYS if k not in src]
        problems += [f'{label}: source: unknown key {k!r}' for k in src if k not in SOURCE_KEYS]
    edits = rec.get('edits')
    if not isinstance(edits, list) or not edits:
        problems.append(f'{label}: edits must be a non-empty list')
        return [], problems, warnings
    out = []
    for i, e in enumerate(edits):
        where = f'{label}, edit {i}'
        if not isinstance(e, dict):
            problems.append(f'{where}: not an object')
            continue
        bad = [f'{where}: missing key {k!r}' for k in EDIT_KEYS if k not in e]
        bad += [f'{where}: unknown key {k!r}' for k in e if k not in EDIT_KEYS]
        nums = {}
        for k in ('device_address', 'file_offset'):
            v = e.get(k)
            if k in e and not (isinstance(v, str) and HEX_INT.fullmatch(v)):
                bad.append(f'{where}: {k} {v!r} is not a 0x… hex string')
            elif k in e:
                nums[k] = int(v, 16)
        data = {}
        for k in ('expected', 'new'):
            if k in e:
                try:
                    data[k] = parse_bytes(e[k])
                except ValueError as err:
                    bad.append(f'{where}: {k}: {err}')
        if len(data) == 2:
            if not data['expected']:
                bad.append(f'{where}: expected is empty')
            elif len(data['expected']) != len(data['new']):
                bad.append(f'{where}: expected is {len(data["expected"])} bytes, new {len(data["new"])}; '
                           f'they must be the same length')
            elif data['expected'] == data['new']:
                bad.append(f'{where}: new is the same as expected')
        problems += bad
        if not bad:
            out.append(Edit(label, i, nums['file_offset'], nums['device_address'], data['expected'], data['new']))
    return out, problems, warnings


def check_source(image, rec, label):
    src = rec.get('source')
    if not isinstance(src, dict):
        return []
    have = {'size': len(image), 'sha256': hashlib.sha256(image).hexdigest(), 'crc32': zlib.crc32(image)}
    return [f'{label}: source {k} is {src[k]!r}, the image\'s is {v!r}'
            for k, v in have.items() if k in src and src[k] != v]


def data_blocks(image):
    """Returns (blocks, problems): the stream's blocks once it is one clean application ending at the file's end."""
    end, _, apps, problems, _ = boot.walk(image)
    problems = [f'image: {p}' for p in problems]
    if end is not None and end != len(image):
        problems.append(f'image: the boot stream ends at 0x{end:x}, {len(image) - end} bytes before the end of the file')
    if end is not None and apps != 1:
        problems.append(f'image: {apps} applications in the stream; an OS image has one')
    if problems:
        return [], problems
    blocks, found, _ = ldr.parse_stream(image)
    return blocks, [f'image: {m}' for sev, m in found if sev == 'error']


def check_edit(image, blocks, e):
    """None when the edit is where its record says, else the problem."""
    where = f'{e.record}, edit {e.index} at 0x{e.offset:x}'
    end = e.offset + len(e.expected)
    for b in blocks:
        start = b.offset + ldr.HEADER_SIZE
        if not b.offset <= e.offset < start + len(b.payload):
            continue
        if e.offset < start:
            return f'{where}: lies in the header of block {b.index} (at 0x{b.offset:x})'
        if b.flags & NOT_DATA:
            return f'{where}: block {b.index} is not a plain data block (flags 0x{b.flags:04x})'
        if end > start + len(b.payload):
            return f'{where}: runs 0x{end - start - len(b.payload):x} bytes past the end of block {b.index}'
        address = b.target + e.offset - start
        if address != e.address:
            return f'{where}: maps to device address 0x{address:08x} (block {b.index}), not 0x{e.address:08x}'
        if image[e.offset:end] != e.expected:
            return f'{where}: the image holds {image[e.offset:end].hex()}, not the expected {e.expected.hex()}'
        return None
    return f'{where}: past the end of the boot stream (0x{len(image):x} bytes)'


def overlaps(edits):
    problems, last = [], None
    for e in sorted(edits, key=lambda e: e.offset):
        if last is not None and e.offset < last.offset + len(last.expected):
            problems.append(f'{e.record}, edit {e.index} (0x{e.offset:x}) overlaps {last.record}, edit {last.index} '
                            f'(0x{last.offset:x}+{len(last.expected)})')
        if last is None or e.offset + len(e.expected) > last.offset + len(last.expected):
            last = e
    return problems


def check(image, records, allow_draft=False):
    """records: [(label, record)] in order. Returns (edits in order, problems, warnings)."""
    edits, problems, warnings = [], [], []
    blocks, stream = data_blocks(image)
    problems += stream
    for label, rec in records:
        es, p, w = check_record(rec, label, allow_draft)
        if isinstance(rec, dict):
            p += check_source(image, rec, label)
        edits += es
        problems += p
        warnings += w
    if blocks:
        problems += [p for p in (check_edit(image, blocks, e) for e in edits) if p]
    problems += overlaps(edits)
    return edits, problems, warnings


def apply(image, edits):
    """The patched image, checked: the same stream, nothing changed outside the edits, and opz_os_write accepts it."""
    out = bytearray(image)
    for e in edits:
        out[e.offset:e.offset + len(e.new)] = e.new
    out = bytes(out)
    inside = set()
    for e in edits:
        inside.update(range(e.offset, e.offset + len(e.new)))
    if len(out) != len(image) or any(a != b and i not in inside for i, (a, b) in enumerate(zip(image, out))):
        raise AssertionError('bytes outside the edits changed')
    problems, _ = osw.check_files(out, crc_text(out))
    if problems:
        raise AssertionError(f'the patched image fails opz_os_write\'s check: {problems}')
    return out


def crc_text(image):
    return str(zlib.crc32(image)).encode('ascii')


def describe(image):
    return {'size': len(image), 'sha256': hashlib.sha256(image).hexdigest(), 'crc32': zlib.crc32(image)}


def check_out_dir(out, repo=ROOT):
    """The real path of `out`; raises SystemExit if it is inside a git checkout and not ignored there."""
    real = os.path.realpath(out)
    roots = {c for c in (zfw._checkout(real), os.path.realpath(repo)) if c and
             (real == c or real.startswith(c.rstrip(os.sep) + os.sep))}
    for root in roots:
        if real == root:
            raise SystemExit(f'{out} is the checkout {root} itself: write to a git-ignored folder in it or outside it')
        try:
            r = subprocess.run(['git', '-C', root, 'check-ignore', '-q', os.path.relpath(real, root) + '/'],
                               capture_output=True)
        except OSError:
            raise SystemExit(f'{out} is inside the checkout {root} and git is not there to say it is ignored')
        if r.returncode != 0:
            raise SystemExit(f'{out} is inside the checkout {root} and not ignored by git; refusing to write '
                             f'firmware there (dumps/ and build/ are ignored)')
    return Path(real)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    for c in ('check', 'apply'):
        p = sub.add_parser(c)
        p.add_argument('image', help='your own os.ldr (or opz.ldr)')
        p.add_argument('records', nargs='+', help='patch records (JSON), applied in this order')
        p.add_argument('--allow-draft', action='store_true', help='apply DRAFT records too (spare-unit trial only)')
        if c == 'apply':
            p.add_argument('--out-dir', help='default dumps/fwpatch-<UTC time>/ (must be git-ignored or outside)')
            p.add_argument('--force', action='store_true', help='overwrite an os.ldr already in --out-dir')
    args = ap.parse_args(argv)

    image = Path(args.image).read_bytes()
    records, problems = [], []
    for path in args.records:
        raw = Path(path).read_bytes()
        try:
            rec = json.loads(raw)
        except ValueError as e:
            problems.append(f'{path}: not JSON ({e})')
            continue
        name = rec.get('name') if isinstance(rec, dict) else None
        records.append((name if isinstance(name, str) and name else path, rec, path, hashlib.sha256(raw).hexdigest()))
    labels = [r[0] for r in records]
    problems += [f'{n}: given twice' for n in sorted({n for n in labels if labels.count(n) > 1})]

    print(f'image: size {len(image)}  crc32 {zlib.crc32(image)}  sha256 {hashlib.sha256(image).hexdigest()}')
    edits, p, warnings = check(image, [(label, rec) for label, rec, _, _ in records], args.allow_draft)
    problems += p
    for label, rec, path, _ in records:
        n = sum(1 for e in edits if e.record == label)
        print(f'record {label} ({path}): {n} edit(s), {sum(len(e.new) for e in edits if e.record == label)} bytes')
    for w in warnings:
        print(f'WARNING: {w}')
    if problems:
        print('\n'.join(f'PROBLEM: {p}' for p in problems))
        raise SystemExit('nothing written')
    if args.cmd == 'check':
        print(f'all {len(edits)} edit(s) of {len(records)} record(s) check out; nothing written')
        return 0

    d = check_out_dir(args.out_dir) if args.out_dir else \
        check_out_dir(ROOT / 'dumps' / f'fwpatch-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}')
    if (d / 'os.ldr').exists() and not args.force:
        raise SystemExit(f'{d / "os.ldr"} exists; pass --force to overwrite it. Nothing written')
    out = apply(image, edits)
    manifest = {
        'tool': 'opz_fwpatch.py',
        'input': describe(image),
        'records': [{'name': label, 'file': os.path.basename(path), 'sha256': sha, 'status': rec.get('status')}
                    for label, rec, path, sha in records],
        'allow_draft': args.allow_draft,
        'output': describe(out),
    }
    d.mkdir(parents=True, exist_ok=True)
    (d / 'os.ldr').write_bytes(out)
    (d / 'os.crc32').write_bytes(crc_text(out))
    (d / 'fwpatch.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'output: size {len(out)}  crc32 {zlib.crc32(out)}  sha256 {hashlib.sha256(out).hexdigest()}')
    print(f'wrote {d / "os.ldr"}, {d / "os.crc32"} and {d / "fwpatch.json"}. Keep them on this computer: they are '
          f'teenage engineering\'s code, never commit or share them.')
    print(f'Next, offline: python3 tools/opz_os_write.py frames {shlex.quote(str(d / "os.ldr"))} '
          f'{shlex.quote(str(d / "os.crc32"))}\n'
          f'Install only on a spare unit, after recovery is proven; always with this os.crc32 (the bootloader '
          f'accepts a changed os.ldr whose CRC matches; a mismatch is untested, Q-48).')
    return 0


if __name__ == '__main__':
    sys.exit(main())
