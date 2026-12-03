#!/usr/bin/env python3
"""Find the single blank Hyper-V data disk that will hold the MongoDB ZFS pool.

Usage: find_data_disk.py <expected size in bytes>

A disk qualifies only if it is a whole, writable disk of exactly the expected
size with no partitions, filesystem/RAID/ZFS signature or mount. Exactly one
must qualify, otherwise nothing is touched. Prints JSON {"device", "path"},
where path is a stable /dev/disk/by-id link when one exists.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

LSBLK = ['lsblk', '--json', '--bytes', '--paths', '--output', 'NAME,TYPE,SIZE,RO,FSTYPE,MOUNTPOINT']
BY_ID = Path('/dev/disk/by-id')


def _flag(value):
    return value is True or str(value).strip().lower() in ('1', 'true')


def candidates(tree, size):
    found = []
    for dev in tree.get('blockdevices', []):
        if dev.get('type') != 'disk' or _flag(dev.get('ro')):
            continue
        if int(dev.get('size') or 0) != size:
            continue
        if dev.get('children') or dev.get('fstype') or dev.get('mountpoint'):
            continue
        found.append(dev['name'])
    return found


def stable_path(device, by_id=BY_ID):
    """Prefer wwn-/scsi- links so the pool survives device renumbering."""
    if not by_id.is_dir():
        return device
    real = os.path.realpath(device)
    links = sorted(link.name for link in by_id.iterdir()
                   if '-part' not in link.name and os.path.realpath(link) == real)
    for prefix in ('wwn-', 'scsi-', ''):
        for name in links:
            if name.startswith(prefix):
                return str(by_id / name)
    return device


def find(size, run=subprocess.run, by_id=BY_ID):
    tree = json.loads(run(LSBLK, capture_output=True, text=True, check=True, timeout=30).stdout)
    found = candidates(tree, size)
    if len(found) != 1:
        raise RuntimeError('Expected exactly one blank %d-byte data disk; found %s. '
                           'Nothing was changed. Check the Hyper-V data.vhdx attachment.' % (size, found))
    device = found[0]
    # lsblk relies on udev's cache; ask wipefs directly before ZFS takes the disk.
    signatures = run(['wipefs', '--no-act', '--noheadings', device],
                     capture_output=True, text=True, check=True, timeout=30).stdout.strip()
    if signatures:
        raise RuntimeError('Data disk %s already carries signatures; refusing to use it:\n%s' % (device, signatures))
    return {'device': device, 'path': stable_path(device, by_id)}


if __name__ == '__main__':
    try:
        print(json.dumps(find(int(sys.argv[1]))))
    except (IndexError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
