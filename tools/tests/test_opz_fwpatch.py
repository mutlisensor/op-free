"""Offline tests for tools/opz_fwpatch.py on a synthetic boot stream (and on the real 1.2.45 os.ldr if a dump is
here). Run:
    python3 -m unittest discover -s tools/tests
"""

import contextlib
import glob
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import opz_fwpatch as fwp  # noqa: E402
import opz_os_read as osr  # noqa: E402
import opz_os_write as osw  # noqa: E402
import opz_verify as ldr  # noqa: E402

# The synthetic image: FIRST|IGNORE, data block A, data block B, a FILL block, FINAL (DMA width 4, as in opz.ldr).
A_AT, A_TARGET, A_LEN = 0x20, 0x81000000, 0x100
B_AT, B_TARGET, B_LEN = 0x130, 0x81100000, 0x80
FILL_HEADER = 0x1b0


def image():
    a = bytes(range(256))[:A_LEN]
    b = bytes(range(255, -1, -1))[:B_LEN]
    body = (ldr.pack_header(4, A_TARGET, A_LEN, 0) + a + ldr.pack_header(4, B_TARGET, B_LEN, 0) + b
            + ldr.pack_header(ldr.BFLAG_FILL | 4, 0x81200000, 0x40, 0))
    first = ldr.pack_header(ldr.BFLAG_FIRST | ldr.BFLAG_IGNORE | 4, 0x11A00000, 0, ldr.HEADER_SIZE + len(body))
    out = first + body + ldr.pack_header(ldr.BFLAG_FINAL | 4, 0x11A00000, 0, 0)
    assert out[A_AT:A_AT + A_LEN] == a and out[B_AT:B_AT + B_LEN] == b
    return out


def address(off):
    if A_AT <= off < A_AT + A_LEN:
        return A_TARGET + off - A_AT
    if B_AT <= off < B_AT + B_LEN:
        return B_TARGET + off - B_AT
    return 0x80000000


def edit(img, off, new, **over):
    e = {'what': 'a change', 'device_address': f'0x{address(off):08x}', 'file_offset': f'0x{off:x}',
         'expected': img[off:off + len(new)].hex(), 'new': new.hex(), 'evidence': '[code] test'}
    e.update(over)
    return e


def record(img, edits, name='mod', status='tested on a spare unit', **over):
    rec = {'name': name, 'status': status, 'description': 'test',
           'source': {'file': 'opz.ldr', 'firmware': 'test', 'size': len(img),
                      'sha256': hashlib.sha256(img).hexdigest(), 'crc32': zlib.crc32(img)},
           'edits': [edit(img, off, new) for off, new in edits], 'revert': 'official firmware', 'risk': 'none'}
    rec.update(over)
    return rec


def problems(img, *recs, allow_draft=False):
    return fwp.check(img, [(r.get('name', '?'), r) for r in recs], allow_draft)[1]


class Checks(unittest.TestCase):
    def setUp(self):
        self.img = image()

    def assertProblem(self, text, img, *recs, **kw):
        found = problems(img, *recs, **kw)
        self.assertTrue(any(text in p for p in found), f'{text!r} not in {found}')

    def test_clean_record_passes(self):
        self.assertEqual(problems(self.img, record(self.img, [(A_AT + 8, b'\x01\x02'), (B_AT, b'\xaa')])), [])

    def test_source_must_match_exactly(self):
        for key, value in (('size', 1), ('sha256', '00' * 32), ('crc32', 1)):
            with self.subTest(key):
                rec = record(self.img, [(A_AT, b'\x55')])
                rec['source'][key] = value
                self.assertProblem(f'source {key}', self.img, rec)

    def test_records_for_another_image_are_refused(self):
        other = bytearray(self.img)
        other[A_AT + 1] ^= 1
        self.assertProblem('source sha256', self.img, record(bytes(other), [(A_AT + 4, b'\x55')]))

    def test_expected_and_address(self):
        rec = record(self.img, [(A_AT, b'\x55')])
        rec['edits'][0]['expected'] = '77'
        self.assertProblem('not the expected 77', self.img, rec)
        rec = record(self.img, [(A_AT, b'\x55')])
        rec['edits'][0]['device_address'] = f'0x{A_TARGET + 1:08x}'
        self.assertProblem('maps to device address', self.img, rec)

    def test_only_inside_one_data_block(self):
        for off, n, text in ((A_AT - 4, 2, 'header of block 1'), (A_AT + A_LEN - 1, 2, 'past the end of block 1'),
                             (FILL_HEADER + 2, 1, 'header of block 3'), (4, 1, 'header of block 0'),
                             (len(self.img) + 4, 1, 'past the end of the boot stream')):
            with self.subTest(hex(off)):
                rec = record(self.img, [(A_AT, b'\x55')])
                rec['edits'][0].update(file_offset=f'0x{off:x}', expected='00' * n, new='11' * n)
                self.assertProblem(text, self.img, rec)

    def test_non_data_block_is_refused(self):
        img = bytearray(self.img)
        img[A_AT - ldr.HEADER_SIZE:A_AT] = ldr.pack_header(ldr.BFLAG_CALLBACK | 4, A_TARGET, A_LEN, 0)
        img = bytes(img)
        self.assertProblem('not a plain data block (flags 0x0404)', img, record(img, [(A_AT, b'\x55')]))

    def test_record_shape(self):
        cases = [
            ({'expected': '0001', 'new': '02'}, 'same length'),
            ({'new': None}, 'not a hex string'),
            ({'new': 'zz'}, 'new:'),
            ({'expected': '', 'new': ''}, 'expected is empty'),
            ({'file_offset': 32}, 'not a 0x… hex string'),
            ({'device_address': '81000000'}, 'not a 0x… hex string'),
            ({'colour': 'red'}, "unknown key 'colour'"),
        ]
        for over, text in cases:
            with self.subTest(text):
                rec = record(self.img, [(A_AT, b'\x55')])
                rec['edits'][0].update(over)
                self.assertProblem(text, self.img, rec)
        rec = record(self.img, [(A_AT, b'\x55')])
        rec['edits'][0]['new'] = rec['edits'][0]['expected']
        self.assertProblem('same as expected', self.img, rec)
        rec = record(self.img, [(A_AT, b'\x55')])
        del rec['risk'], rec['edits'][0]['evidence']
        self.assertProblem("missing key 'risk'", self.img, rec)
        self.assertProblem("missing key 'evidence'", self.img, rec)
        self.assertProblem('non-empty list', self.img, record(self.img, []))
        self.assertProblem("unknown key 'extra'", self.img, record(self.img, [(A_AT, b'\x55')], extra=1))

    def test_overlaps_are_refused(self):
        self.assertProblem('overlaps mod, edit 0', self.img,
                           record(self.img, [(A_AT, b'\x55\x55\x55'), (A_AT + 2, b'\x66')]))
        self.assertProblem('overlaps one, edit 0', self.img, record(self.img, [(B_AT, b'\x55\x55')], name='one'),
                           record(self.img, [(B_AT + 1, b'\x66')], name='two'))
        self.assertEqual(problems(self.img, record(self.img, [(B_AT, b'\x55\x55')], name='one'),
                                  record(self.img, [(B_AT + 2, b'\x66')], name='two')), [])

    def test_draft(self):
        rec = record(self.img, [(A_AT, b'\x55')], status='DRAFT, do not apply')
        self.assertProblem('refused without --allow-draft', self.img, rec)
        edits, found, warnings = fwp.check(self.img, [('mod', rec)], allow_draft=True)
        self.assertEqual((len(edits), found), (1, []))
        self.assertIn('DRAFT', warnings[0])

    def test_bad_stream(self):
        img = self.img + b'\x00' * 16
        self.assertProblem('bytes before the end of the file', img, record(img, [(A_AT, b'\x55')]))


class Apply(unittest.TestCase):
    def setUp(self):
        self.img = image()

    def test_only_the_edits_change_and_os_write_accepts_it(self):
        a = record(self.img, [(A_AT + 8, b'\x01\x02')], name='a')
        b = record(self.img, [(B_AT + 3, b'\xee')], name='b')
        edits, found, _ = fwp.check(self.img, [('a', a), ('b', b)])
        self.assertEqual(found, [])
        out = fwp.apply(self.img, edits)
        self.assertEqual([i for i in range(len(out)) if out[i] != self.img[i]], [A_AT + 8, A_AT + 9, B_AT + 3])
        self.assertEqual(osw.check_files(out, fwp.crc_text(out))[0], [])
        reverse = fwp.apply(self.img, fwp.check(self.img, [('b', b), ('a', a)])[0])
        self.assertEqual(out, reverse)


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            rc = fwp.main(argv)
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue()


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.img = image()
        (self.d / 'os.ldr').write_bytes(self.img)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rec, name):
        (self.d / name).write_text(json.dumps(rec))
        return str(self.d / name)

    def test_apply_two_records(self):
        r1 = self.write(record(self.img, [(A_AT, b'\x55')], name='one'), 'one.json')
        r2 = self.write(record(self.img, [(B_AT, b'\x66')], name='two', status='DRAFT, trial'), 'two.json')
        out = self.d / 'out'
        rc, text = run(['apply', str(self.d / 'os.ldr'), r1, r2, '--out-dir', str(out)])
        self.assertEqual(rc, 'nothing written')
        self.assertIn('refused without --allow-draft', text)
        self.assertFalse(out.exists())
        rc, text = run(['apply', str(self.d / 'os.ldr'), r1, r2, '--out-dir', str(out), '--allow-draft'])
        self.assertEqual(rc, 0, text)
        self.assertIn('WARNING: two is a DRAFT', text)
        patched = (out / 'os.ldr').read_bytes()
        self.assertEqual((patched[A_AT], patched[B_AT]), (0x55, 0x66))
        self.assertEqual((out / 'os.crc32').read_bytes(), str(zlib.crc32(patched)).encode())
        manifest = json.loads((out / 'fwpatch.json').read_text())
        self.assertEqual([r['name'] for r in manifest['records']], ['one', 'two'])
        self.assertTrue(manifest['allow_draft'])
        self.assertEqual(manifest['input']['sha256'], hashlib.sha256(self.img).hexdigest())
        self.assertEqual(manifest['output']['crc32'], zlib.crc32(patched))
        rc, text = run(['apply', str(self.d / 'os.ldr'), r1, '--out-dir', str(out)])
        self.assertIn('pass --force', rc)
        rc, _ = run(['apply', str(self.d / 'os.ldr'), r1, '--out-dir', str(out), '--force'])
        self.assertEqual(rc, 0)

    def test_check_writes_nothing(self):
        r1 = self.write(record(self.img, [(A_AT, b'\x55')]), 'one.json')
        before = sorted(os.listdir(self.d))
        rc, text = run(['check', str(self.d / 'os.ldr'), r1])
        self.assertEqual(rc, 0, text)
        self.assertIn('check out; nothing written', text)
        self.assertEqual(sorted(os.listdir(self.d)), before)

    def test_bad_json_and_duplicates(self):
        (self.d / 'bad.json').write_text('{')
        r1 = self.write(record(self.img, [(A_AT, b'\x55')]), 'one.json')
        rc, text = run(['check', str(self.d / 'os.ldr'), str(self.d / 'bad.json'), r1, r1])
        self.assertEqual(rc, 'nothing written')
        self.assertIn('not JSON', text)
        self.assertIn('mod: given twice', text)


class OutputFolder(unittest.TestCase):
    def test_refuses_the_repository_where_not_ignored(self):
        for d in ('tools/x', 'docs', ''):
            with self.subTest(d), self.assertRaises(SystemExit):
                fwp.check_out_dir(fwp.ROOT / d)

    @unittest.skipUnless(shutil.which('git'), 'git is not installed')
    def test_ignored_folder_or_outside(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(fwp.check_out_dir(os.path.join(d, 'fw'), repo=d + '-elsewhere'),
                             Path(os.path.realpath(os.path.join(d, 'fw'))))
            subprocess.run(['git', 'init', '-q', d], check=True)
            out = os.path.join(d, 'dumps', 'fwpatch-x')
            with self.assertRaisesRegex(SystemExit, 'not ignored'):
                fwp.check_out_dir(out, repo=d)
            with open(os.path.join(d, '.gitignore'), 'w') as f:
                f.write('dumps/\n')
            self.assertEqual(fwp.check_out_dir(out, repo=d), Path(os.path.realpath(out)))


def _real_os():
    for path in sorted(glob.glob(str(fwp.ROOT / 'dumps' / '*' / 'os.ldr'))):
        data = Path(path).read_bytes()
        if hashlib.sha256(data).hexdigest() == osr.EXPECTED['os.ldr']['sha256']:
            return data
    return None


REAL_OS = _real_os()


@unittest.skipUnless(REAL_OS, "no dumps/*/os.ldr of 1.2.45 here")
class RealImage(unittest.TestCase):
    def test_overload_line_maps(self):
        """The CPU overload line (research/cpu-headroom.md §3.1): 16 bytes at 0xc1054 = device 0x8110f5fc."""
        new = (355000).to_bytes(8, 'little') + (330000).to_bytes(8, 'little')
        rec = {'name': 'line', 'status': 'test', 'description': 'test', 'revert': 'r', 'risk': 'r',
               'source': {'file': 'opz.ldr', 'firmware': '1.2.45', **fwp.describe(REAL_OS)},
               'edits': [{'what': 'line', 'device_address': '0x8110f5fc', 'file_offset': '0xc1054',
                          'expected': ((290000).to_bytes(8, 'little') + (265000).to_bytes(8, 'little')).hex(),
                          'new': new.hex(), 'evidence': '[code] 0x80118e0a'}]}
        edits, found, _ = fwp.check(REAL_OS, [('line', rec)])
        self.assertEqual(found, [])
        out = fwp.apply(REAL_OS, edits)
        self.assertEqual(sum(a != b for a, b in zip(out, REAL_OS)), 6)       # the low bytes of two u64s
        self.assertEqual(out[0xc1054:0xc1064], new)


if __name__ == '__main__':
    unittest.main()
