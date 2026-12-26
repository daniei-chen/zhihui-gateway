"""A partial procfs socket inventory cannot establish that writer ports are idle."""
from pathlib import Path
import sys
import tempfile
import unittest


OPS = Path(__file__).resolve().parents[2] / 'ops' / 'writer-guard'
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from writer_inventory import LinuxInventory, Rejected  # noqa: E402


HEADER = ('  sl  local_address rem_address   st tx_queue rx_queue tr tm->when '
          'retrnsmt   uid  timeout inode   \n')
HEADERS = {'tcp': HEADER, 'tcp6': HEADER.replace('rem_address', '   remote_address')}
V4 = ('   0: 0100007F:1EBA 00000000:0000 0A 00000000:00000000 00:00000000 '
      '00000000  1000  0  42 1 0000000000000000 100 0 0 10 0\n')
V6 = ('   1: 00000000000000000000000001000000:1EB9 00000000000000000000000000000000:0000 '
      '0A 00000000:00000000 00:00000000 00000000  1000  0  43 1 0000000000000000 100 0 0 10 0\n')


class WriterListenerInventoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.inventory = LinuxInventory()
        self.inventory.proc = Path(folder.name)
        self.net = self.inventory.proc / 'net'
        self.net.mkdir()
        for name, header in HEADERS.items():
            (self.net / name).write_text(header, encoding='ascii')

    def test_both_tables_can_be_header_only(self):
        self.assertEqual(self.inventory.listeners(), [])

    def test_only_listening_writer_ports_are_returned_once_in_order(self):
        (self.net / 'tcp').write_text(HEADER + V4 + V4.replace('1EBA', '0050'), encoding='ascii')
        self.assertEqual(self.inventory.listeners(), [7866])
        (self.net / 'tcp6').write_text(HEADERS['tcp6'] + V6, encoding='ascii')
        self.assertEqual(self.inventory.listeners(), [7865, 7866])
        (self.net / 'tcp').write_text(HEADER + V4.replace('1EBA', '1EB9'), encoding='ascii')
        self.assertEqual(self.inventory.listeners(), [7865])
        (self.net / 'tcp').write_text(HEADER, encoding='ascii')
        self.assertEqual(self.inventory.listeners(), [7865])

    def test_non_listening_states_do_not_block_writer_ports(self):
        established = V4.replace('00000000:0000 0A', '0100007F:D123 01')
        time_wait = ('   1: 0100007F:1EB9 0100007F:D124 06 00000000:00000000 '
                     '03:00000100 00000000  0  0  0 3 0000000000000000\n')
        (self.net / 'tcp').write_text(HEADER + established + time_wait, encoding='ascii')
        self.assertEqual(self.inventory.listeners(), [])

    def test_missing_or_corrupt_header_cannot_hide_first_listener(self):
        for name, row in (('tcp', V4), ('tcp6', V6)):
            for table in ('', '  \n', 'header\n', row, row + row, HEADERS[name] * 2,
                          HEADERS[name].replace(' st ', ' xx '), HEADERS[name].split(' tx_queue')[0]):
                with self.subTest(name=name, table=table), self.assertRaises(Rejected):
                    (self.net / name).write_text(table, encoding='ascii')
                    self.inventory.listeners()
            (self.net / name).write_text(HEADERS[name], encoding='ascii')

    def test_invalid_state_in_either_table_aborts_inventory(self):
        for name, row in (('tcp', V4), ('tcp6', V6)):
            for state in ('A', '0a', '0G', '00', 'FF', '010'):
                with self.subTest(name=name, state=state), self.assertRaises(Rejected):
                    table = HEADERS[name] + row + row.replace(' 0A ', f' {state} ')
                    (self.net / name).write_text(table, encoding='ascii')
                    self.inventory.listeners()
            (self.net / name).write_text(HEADERS[name], encoding='ascii')

    def test_each_row_requires_a_slot_and_both_endpoints_of_the_right_family(self):
        for row in ('\n', V6, V4.split(' 00000000:00000000')[0],
                    V4.replace('0:', 'x:', 1), V4.replace('1EBA', '1EB'),
                    V4.replace('1EBA', '11EBA'), V4.replace('1EBA', 'ZZZZ'),
                    V4.replace('0100007F', '0100007Z'), V4.replace('0000 0A ', 'XYZ 01 '),
                    V4.replace('1EBA', 'ZZZZ').replace(' 0A ', ' 01 ')):
            with self.subTest(row=row), self.assertRaises(Rejected):
                (self.net / 'tcp').write_text(HEADER + row, encoding='ascii')
                self.inventory.listeners()

    def test_unavailable_or_non_ascii_table_fails_closed(self):
        path = self.net / 'tcp6'
        path.unlink()
        with self.assertRaises(Rejected):
            self.inventory.listeners()
        path.write_bytes(HEADERS['tcp6'].encode('ascii') + b'\xff')
        with self.assertRaises(Rejected):
            self.inventory.listeners()
