import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('finder', ROOT / 'ansible/files/find_data_disk.py')
finder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(finder)

GIB20 = 20 * 1024 ** 3


def tree(*extra):
    return {'blockdevices': [
        {'name': '/dev/sda', 'type': 'disk', 'size': 40 * 1024 ** 3, 'ro': False, 'fstype': None, 'mountpoint': None,
         'children': [{'name': '/dev/sda1', 'type': 'part', 'size': 1, 'ro': False, 'fstype': 'xfs', 'mountpoint': '/'}]},
        {'name': '/dev/sr0', 'type': 'rom', 'size': GIB20, 'ro': True, 'fstype': 'iso9660', 'mountpoint': None},
        *extra]}


BLANK = {'name': '/dev/sdb', 'type': 'disk', 'size': GIB20, 'ro': False, 'fstype': None, 'mountpoint': None}


class FinderTest(unittest.TestCase):
    def runner(self, layout, signatures=''):
        def run(argv, **kwargs):
            out = json.dumps(layout) if argv[0] == 'lsblk' else signatures
            return subprocess.CompletedProcess(argv, 0, out, '')
        return run

    def test_single_blank_disk_selected(self):
        self.assertEqual(finder.candidates(tree(BLANK), GIB20), ['/dev/sdb'])

    def test_root_disk_and_cdrom_never_selected(self):
        self.assertEqual(finder.candidates(tree(), GIB20), [])
        self.assertEqual(finder.candidates(tree(), 40 * 1024 ** 3), [])

    def test_wrong_size_partitioned_or_formatted_disks_refused(self):
        for disk in ({**BLANK, 'size': GIB20 + 512}, {**BLANK, 'fstype': 'zfs_member'},
                     {**BLANK, 'children': [{'name': '/dev/sdb1'}]}, {**BLANK, 'ro': '1'}):
            self.assertEqual(finder.candidates(tree(disk), GIB20), [])

    def test_ambiguous_disks_refused(self):
        other = {**BLANK, 'name': '/dev/sdc'}
        with self.assertRaises(RuntimeError):
            finder.find(GIB20, run=self.runner(tree(BLANK, other)), by_id=Path('/nonexistent'))

    def test_wipefs_signature_refused(self):
        with self.assertRaises(RuntimeError):
            finder.find(GIB20, run=self.runner(tree(BLANK), '0x1000 zfs_member'), by_id=Path('/nonexistent'))

    def test_prefers_stable_by_id_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = Path(tmp) / 'sdb'
            device.touch()
            by_id = Path(tmp) / 'by-id'
            by_id.mkdir()
            os.symlink(device, by_id / 'scsi-3600224801234')
            os.symlink(device, by_id / 'wwn-0x600224801234')
            os.symlink(Path(tmp) / 'sdb1', by_id / 'wwn-0x600224801234-part1')
            layout = tree({**BLANK, 'name': str(device)})
            result = finder.find(GIB20, run=self.runner(layout), by_id=by_id)
            self.assertEqual(result, {'device': str(device), 'path': str(by_id / 'wwn-0x600224801234')})

    def test_falls_back_to_device_without_by_id(self):
        result = finder.find(GIB20, run=self.runner(tree(BLANK)), by_id=Path('/nonexistent'))
        self.assertEqual(result['path'], '/dev/sdb')


if __name__ == '__main__':
    unittest.main()
