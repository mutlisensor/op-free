"""Offline tests for tools/opz_boot_read.py against a fake update-mode console. Run:
    python3 -m unittest discover -s tools/tests
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import opz_boot_read as boot  # noqa: E402
import opz_os_read as osr  # noqa: E402
import opz_verify as ldr  # noqa: E402
from test_opz_os_read import Clock, log, reply, unescape  # noqa: E402


def app(target, data):
    """One application as TE lays it out: FIRST|IGNORE header pointing at FINAL, a data block, a FILL block, FINAL."""
    body = ldr.pack_header(0, target, len(data), 0) + data + ldr.pack_header(ldr.BFLAG_FILL, target + 0x1000, 64, 0)
    first = ldr.pack_header(ldr.BFLAG_FIRST | ldr.BFLAG_IGNORE, 0x11A00000, 0, ldr.HEADER_SIZE + len(body))
    return first + body + ldr.pack_header(ldr.BFLAG_FINAL, 0x11A00000, 0, 0)


STREAM = app(0x11800000, b'init' * 23) + app(0x82800000, b'Mar 24 2020 ' + bytes(range(256)) * 9)


def flash_with(stream):
    """SPI flash with the stream at REGION_START, erased (0xFF) elsewhere."""
    f = bytearray(b'\xff' * boot.REGION_END)
    f[boot.REGION_START:boot.REGION_START + len(stream)] = stream
    return f


class FakeConsole:
    """Answers 0x00 and 0x17 like the bootloader; anything else fails the test. The first frame is eaten."""

    def __init__(self, clock, flash, silent_at=None):
        self.clock, self.flash, self.silent_at = clock, flash, silent_at
        self.eat_first, self.written, self.queue = True, [], bytearray()

    def write(self, frame):
        self.written.append(frame)
        if self.eat_first:
            self.eat_first = False
            return
        body = unescape(frame[1:])
        routing, mtype, length, payload = body[0], body[1], int.from_bytes(body[2:6], 'big'), body[6:]
        assert frame[0] == 0xC0 and routing == 0x01 and length == len(payload)
        if mtype == 0x00:
            self.queue += reply(0x01, b'')
        elif mtype == 0x17:
            off, n = int.from_bytes(payload[:4], 'big'), int.from_bytes(payload[4:], 'big')
            if off != self.silent_at:
                self.queue += (log('spi read') if off == boot.REGION_START else b'') + reply(0x18, self.flash[off:off + n])
        else:
            raise AssertionError(f'unexpected type 0x{mtype:02x}')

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


class Frames(unittest.TestCase):
    def test_exact_frames(self):
        self.assertEqual(boot.PING, bytes.fromhex('c0 01 00 00 00 00 00'))
        self.assertEqual(boot.READ[0x10000], bytes.fromhex('c0 01 17 00 00 00 08 00 01 00 00 00 00 01 00'))
        self.assertEqual(boot.READ[0x17D00], bytes.fromhex('c0 01 17 00 00 00 08 00 01 7d 5d 00 00 00 01 00'))
        self.assertEqual(len(boot.READ), 1024)
        self.assertEqual(len(boot.ALLOWED_FRAMES), 1025)

    def test_every_other_type_refused(self):
        for t in range(256):
            if t in boot.ALLOWED_TYPES:
                continue
            with self.assertRaises(ValueError, msg=f'type 0x{t:02x}'):
                boot.encode(t)
            with self.assertRaises(ValueError):
                boot.encode(t, bytes.fromhex('00 01 00 00 00 00 01 00'))
        self.assertEqual(boot.ALLOWED_TYPES, frozenset((0x00, 0x17)))

    def test_reads_outside_the_region_refused(self):
        for off, n in ((0x0, 0x100), (0xD000, 0x100), (0xFF00, 0x100), (0x50000, 0x100), (0x10080, 0x100),
                       (0x10000, 0x200), (0x10000, 0x40000), (0x10000, 0)):
            with self.assertRaises(ValueError, msg=f'0x{off:x}+0x{n:x}'):
                boot.encode(0x17, off.to_bytes(4, 'big') + n.to_bytes(4, 'big'))
        for bad in (b'', b'\x00' * 7, b'\x00\x01\x00\x00\x00\x00\x01\x00\x00'):
            with self.assertRaises(ValueError):
                boot.encode(0x17, bad)
        with self.assertRaises(ValueError):
            boot.encode(0x00, b'\x00')

    def test_every_frame_is_well_formed(self):
        for f in boot.ALLOWED_FRAMES:
            body = unescape(f[1:])
            self.assertEqual((f[0], body[0]), (0xC0, 0x01))
            self.assertIn(body[1], boot.ALLOWED_TYPES)
            self.assertEqual(f.count(0xC0), 1)
            self.assertEqual(int.from_bytes(body[2:6], 'big'), len(body) - 6)

    def test_send_refuses_unlisted_bytes(self):
        dev = boot.Device(None, dry_run=True, out=lambda s: None)
        write_spi = bytes.fromhex('c0 01 10 00 00 00 09 00 01 00 00 00 00 00 01 ff')
        for frame in (bytes.fromhex('c0 01 15 00 00 00 00'), write_spi, osr.READ['os.ldr'], boot.PING + b'\x00', b''):
            with self.assertRaises(ValueError):
                dev.send(frame)
        for frame in boot.ALLOWED_FRAMES:
            dev.send(frame)


class Walk(unittest.TestCase):
    def test_two_applications_then_erased(self):
        end, blocks, apps, problems, notes = boot.walk(bytes(flash_with(STREAM)[boot.REGION_START:]))
        self.assertEqual((end, blocks, apps, problems, notes), (len(STREAM), 8, 2, [], []))

    def test_truncated_and_garbage(self):
        self.assertIsNone(boot.walk(STREAM[:-20])[0])
        self.assertIsNone(boot.walk(b'\xff' * 4096)[0])
        self.assertIsNone(boot.walk(b'')[0])

    def test_first_argument_mismatch_is_a_note(self):
        bad = bytearray(STREAM)
        bad[:16] = ldr.pack_header(ldr.BFLAG_FIRST | ldr.BFLAG_IGNORE, 0x11A00000, 0, 0x40)
        end, _, _, problems, notes = boot.walk(bytes(bad))
        self.assertEqual((end, problems, len(notes)), (len(STREAM), [], 1))

    def test_report_finds_the_build_date(self):
        stream, lines = boot.report(STREAM + b'\xff' * 100)
        self.assertEqual(stream, STREAM)
        self.assertIn('build dates in the stream: Mar 24 2020', lines)


class Commands(unittest.TestCase):
    def run_read(self, flash, **fake):
        clock = Clock()
        console = FakeConsole(clock, flash, **fake)
        lines = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(osr, 'time', clock), \
                mock.patch.object(boot, 'find_port', lambda: '/dev/fake'), \
                mock.patch.object(boot, 'Device',
                                  lambda port, dry_run=False: RealDevice(port, dry_run, lines.append, console)):
            code, err = None, None
            try:
                with redirect_stdout(io.StringIO()):
                    code = boot.main(['read', '--out-dir', d])
            except SystemExit as e:
                err = str(e)
            saved = {n: Path(d, n).read_bytes() for n in os.listdir(d)}
        return code, err, lines, console, saved

    def test_read(self):
        flash = flash_with(STREAM)
        code, err, lines, console, saved = self.run_read(flash)
        self.assertIsNone(err)
        self.assertEqual(code, 0)
        self.assertEqual(saved['bootloader.ldr'], STREAM)
        self.assertEqual(saved['spi-0x10000-0x50000.bin'], bytes(flash[boot.REGION_START:]))
        self.assertEqual(console.written, [boot.PING, boot.PING, *boot.READ.values()])
        self.assertIn('  << LOG spi read', lines)
        self.assertTrue(any('DIFFERENT' in l for l in lines))     # not 1.1.35's size

    def test_silence_saves_nothing(self):
        code, err, _, console, saved = self.run_read(flash_with(STREAM), silent_at=0x20000)
        self.assertIn('0x20000: no reply', err)
        self.assertEqual(saved, {})
        self.assertEqual(console.written[-1], boot.READ[0x20000])

    def test_no_stream_keeps_only_the_raw_region(self):
        code, err, lines, _, saved = self.run_read(bytearray(b'\xff' * boot.REGION_END))
        self.assertEqual(code, 1)
        self.assertEqual(list(saved), ['spi-0x10000-0x50000.bin'])

    def test_no_pong_sends_nothing_else(self):
        clock = Clock()
        console = FakeConsole(clock, flash_with(STREAM))
        console.write = console.written.append                    # a console that never answers
        dev = RealDevice('/dev/fake', False, lambda s: None, console)
        with mock.patch.object(osr, 'time', clock), self.assertRaises(SystemExit):
            boot.cmd_read(dev, type('A', (), {'out_dir': None})())
        self.assertEqual(console.written, [boot.PING, boot.PING])

    def test_dry_run_opens_no_port(self):
        lines = []
        with mock.patch.object(boot, 'find_port', side_effect=AssertionError('port opened')):
            dev = boot.Device(None, dry_run=True, out=lines.append)
            boot.cmd_read(dev, type('A', (), {'out_dir': None})())
        self.assertIn('  >> ' + boot.READ[0x10000].hex(' '), lines)


RealDevice = boot.Device


if __name__ == '__main__':
    unittest.main()
