"""Offline tests for tools/opz_os_write.py against a fake update-mode console. Run:
    python3 -m unittest discover -s tools/tests
"""

import io
import os
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import opz_os_read as osr  # noqa: E402
import opz_os_write as osw  # noqa: E402
import opz_verify as ldr  # noqa: E402
from test_opz_os_read import Clock, log, reply, unescape  # noqa: E402


def image(n):
    """A one-application boot stream of exactly n bytes (n >= 64), its data full of C0 and 7D."""
    data = (bytes(range(256)) + b'\xc0\x7d' * 8) * (n // 272 + 1)
    data = data[:n - 64]
    body = ldr.pack_header(0, 0x82800000, len(data), 0) + data + ldr.pack_header(ldr.BFLAG_FILL, 0x82900000, 64, 0)
    first = ldr.pack_header(ldr.BFLAG_FIRST | ldr.BFLAG_IGNORE, 0x11A00000, 0, ldr.HEADER_SIZE + len(body))
    out = first + body + ldr.pack_header(ldr.BFLAG_FINAL, 0x11A00000, 0, 0)
    assert len(out) == n
    return out


def crc(data):
    return str(zlib.crc32(data)).encode()


class FakeConsole:
    """Takes bytes as the bootloader does (0x11a03c4e, parser 0x11a025b0, handler 0x11a02932) for 0x00, 0x19 and 0x11;
    any other type fails the test. The first write is eaten. stall_after: stop answering after that many 0x12.
    corrupt: store one data byte wrong, so the read-back differs."""

    def __init__(self, clock, files, stall_after=None, corrupt=False):
        self.clock, self.files, self.stall_after, self.corrupt = clock, files, stall_after, corrupt
        self.eat_first, self.written, self.queue, self.uploads = True, [], bytearray(), []
        self.body, self.esc, self.up = None, False, None

    def write(self, data):
        self.written.append(bytes(data))
        if self.eat_first:
            self.eat_first = False
            return
        for b in data:
            self.byte(b)

    def byte(self, b):
        if b == 0xC0:
            self.body, self.esc, self.up = bytearray(), False, None
            return
        if self.esc:
            b, self.esc = b ^ 0x20, False
        elif b == 0x7D:
            self.esc = True
            return
        if self.up is not None:
            return self.data_byte(b)
        if self.body is None:
            return
        self.body.append(b)
        body = self.body
        if len(body) < 6:
            return
        assert body[0] == 0x01
        mtype, length = body[1], int.from_bytes(body[2:6], 'big')
        if mtype == 0x00:
            assert length == 0
            self.queue += reply(0x01, b'')
            self.body = None
        elif mtype == 0x19 and len(body) > 6 and b == 0:
            name = body[6:-1].decode()
            if name in self.files:
                self.queue += log('reading') + reply(0x20, bytes(self.files[name]))
            self.body = None
        elif mtype == 0x11 and len(body) > 10 and b == 0:
            name = body[10:-1].decode()
            self.uploads.append(name)
            self.files[name] = bytearray()          # "w+b"
            self.up = {'name': name, 'count': 4 + len(name) + 1, 'total': length, 'buf': 0, 'acks': 0}
            if self.up['count'] == length:
                self.finish()
        elif mtype not in (0x00, 0x11, 0x19):
            raise AssertionError(f'unexpected type 0x{mtype:02x}')

    def data_byte(self, b):
        up = self.up
        if self.corrupt and up['count'] == 100:
            b ^= 1
        self.files[up['name']].append(b)
        up['count'] += 1
        up['buf'] += 1
        if up['count'] == up['total']:
            self.finish()
        elif up['buf'] == osw.PIECE:
            up['buf'] = 0
            up['acks'] += 1
            if self.stall_after is None or up['acks'] <= self.stall_after:
                self.queue += reply(0x12, b'')

    def finish(self):
        self.queue += log('upload done') + reply(0x13, b'\x01\x00')
        self.up, self.body = None, None

    def flush(self):
        pass

    @property
    def in_waiting(self):
        return len(self.queue)

    def read(self, n):
        if not self.queue:
            self.clock.t += 0.5
            return b''
        out = bytes(self.queue[:n])
        del self.queue[:n]
        self.clock.t += 0.001
        return out

    def reset_input_buffer(self):
        self.queue.clear()

    def close(self):
        pass


RealDevice = osw.Device


class Frames(unittest.TestCase):
    def test_upload_header(self):
        self.assertEqual(osw.upload_header('os.crc32', 10),
                         bytes.fromhex('c0 01 11 00 00 00 17 00 00 00 0a') + b'os.crc32\x00')
        self.assertEqual(osw.upload_header('os.ldr', 828136),       # 4 + 7 + 828136 = 0x0CA2F3
                         bytes.fromhex('c0 01 11 00 0c a2 f3 00 0c a2 e8') + b'os.ldr\x00')

    def test_header_length_bytes_are_escaped(self):
        h = osw.upload_header('os.ldr', 0xC0 - 11)                    # <len> = 0xC0, <size> = 0xB5
        self.assertEqual(h.count(0xC0), 1)
        self.assertEqual(unescape(h[1:])[2:6], bytes.fromhex('00 00 00 c0'))

    def test_other_names_refused(self):
        for bad in ('settings/plugs.json', 'os.ldr\x00', '../os.ldr', 'OS.LDR', 'bootloader.ldr', ''):
            with self.assertRaises(ValueError):
                osw.upload_header(bad, 1)

    def test_pieces(self):
        data = (b'\xc0\x7d' + bytes(range(256))) * 40                 # 10,320 bytes
        ps = osw.pieces(data)
        self.assertEqual(len(ps), 6)
        self.assertTrue(all(0xC0 not in p for p in ps))
        self.assertEqual([len(unescape(p)) for p in ps], [2048] * 5 + [80])
        self.assertEqual(b''.join(unescape(p) for p in ps), data)
        self.assertEqual(osw.pieces(b''), [b''])

    def test_send_refuses_everything_but_ping_and_the_reads(self):
        dev = osw.Device(dry_run=True, out=lambda s: None)
        for frame in (osr.STATS, osr.LIST, bytes.fromhex('c0 01 15 00 00 00 00'), osw.upload_header('os.ldr', 1), b''):
            with self.assertRaises(ValueError):
                dev.send(frame)
        for frame in osw.READ_FRAMES:
            dev.send(frame)
        with self.assertRaises(ValueError):
            dev.send_piece(b'ab\xc0\x01\x15\x00\x00\x00\x00')


class Files(unittest.TestCase):
    def test_good_pair(self):
        img = image(5000)
        self.assertEqual(osw.check_files(img, crc(img))[0], [])

    def test_bad_pairs(self):
        img = image(5000)
        for ldr_bytes, crc_bytes in ((img, crc(img) + b'\n'), (img, b'12345'), (img, b''),
                                     (img[:-1], crc(img[:-1])), (img + b'\xff', crc(img + b'\xff')),
                                     (b'not an ldr', crc(b'not an ldr')), (b'', b'0')):
            self.assertNotEqual(osw.check_files(ldr_bytes, crc_bytes)[0], [], msg=repr(crc_bytes))


class Write(unittest.TestCase):
    def run_write(self, new, old, extra=(), **fake):
        clock = Clock()
        console = FakeConsole(clock, {k: bytearray(v) for k, v in old.items()}, **fake)
        lines = []
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'new.ldr').write_bytes(new['os.ldr'])
            Path(d, 'new.crc32').write_bytes(new['os.crc32'])
            out = Path(d, 'out')
            with mock.patch.object(osw, 'time', clock), mock.patch.object(osr, 'time', clock), \
                    mock.patch.object(osw, 'Device',
                                      lambda port, dry_run=False: RealDevice(port, dry_run, lines.append, console)):
                code, err = None, None
                try:
                    with redirect_stdout(io.StringIO()):
                        code = osw.main(['write', str(Path(d, 'new.ldr')), str(Path(d, 'new.crc32')),
                                         '--port', '/dev/fake', '--out-dir', str(out), *extra])
                except SystemExit as e:
                    err = str(e)
            before = {p.name: p.read_bytes() for p in (out / 'before').glob('*')} if (out / 'before').exists() else {}
        return code, err, lines, console, before

    def pair(self, n):
        img = image(n)
        return {'os.ldr': img, 'os.crc32': crc(img)}

    def test_write_and_read_back(self):
        old, new = self.pair(3000), self.pair(9000)
        code, err, lines, console, before = self.run_write(new, old)
        self.assertIsNone(err)
        self.assertEqual(code, 0)
        self.assertEqual({k: bytes(v) for k, v in console.files.items()}, new)
        self.assertEqual(before, old)
        self.assertEqual(console.uploads, ['os.ldr', 'os.crc32'])
        self.assertEqual(console.written[:5], [osr.PING, osr.PING, osr.READ['os.ldr'], osr.READ['os.crc32'],
                                               osw.upload_header('os.ldr', 9000)])
        self.assertEqual(len([l for l in lines if 'read back: identical' in l]), 2)

    def test_whole_pieces_end_with_0x13(self):
        old, new = self.pair(3000), self.pair(2 * osw.PIECE)
        code, err, _, console, _ = self.run_write(new, old)
        self.assertIsNone(err)
        self.assertEqual(bytes(console.files['os.ldr']), new['os.ldr'])

    def test_missing_files_are_written(self):
        new = self.pair(5000)
        code, err, lines, console, before = self.run_write(new, {})
        self.assertIsNone(err)
        self.assertEqual(before, {})
        self.assertEqual({k: bytes(v) for k, v in console.files.items()}, new)

    def test_same_bytes_not_written(self):
        new = self.pair(5000)
        code, err, lines, console, _ = self.run_write(new, new)
        self.assertEqual(code, 0)
        self.assertEqual(console.uploads, [])
        self.assertFalse(any(w[:3] == b'\xc0\x01\x11' for w in console.written))

    def test_stall_stops_everything(self):
        old, new = self.pair(3000), self.pair(9000)
        code, err, _, console, before = self.run_write(new, old, stall_after=2)
        self.assertIn('piece 3 of 5: no reply', err)
        self.assertIn(str(Path('before')), err)
        self.assertEqual(console.uploads, ['os.ldr'])
        self.assertEqual(len(console.written), 5 + 3)                 # pings, two reads, header, three pieces
        self.assertEqual(before, old)

    def test_read_back_differs_stops_before_crc(self):
        old, new = self.pair(3000), self.pair(9000)
        code, err, _, console, _ = self.run_write(new, old, corrupt=True)
        self.assertIn('read-back of /yaffs2/os.ldr differs', err)
        self.assertEqual(console.uploads, ['os.ldr'])

    def test_bad_crc_file_sends_nothing(self):
        new = self.pair(5000)
        new['os.crc32'] += b'\n'
        code, err, _, console, _ = self.run_write(new, {})
        self.assertEqual(err, 'nothing sent')
        self.assertEqual(console.written, [])

    def test_dry_run_opens_no_port(self):
        new = self.pair(5000)
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'a.ldr').write_bytes(new['os.ldr'])
            Path(d, 'a.crc32').write_bytes(new['os.crc32'])
            with mock.patch.object(osw.boot, 'find_port', side_effect=AssertionError('port opened')), \
                    redirect_stdout(io.StringIO()) as out:
                code = osw.main(['write', str(Path(d, 'a.ldr')), str(Path(d, 'a.crc32')), '--dry-run'])
            self.assertEqual(code, 0)
            self.assertIn(osw.upload_header('os.ldr', 5000).hex(' '), out.getvalue())


if __name__ == '__main__':
    unittest.main()
