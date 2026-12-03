import base64
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('lab', ROOT / 'scripts/lab.py')
lab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lab)
spec2 = importlib.util.spec_from_file_location('image', ROOT / 'scripts/prepare_image.py')
image = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(image)


class LabTest(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / 'config/lab.example.json').read_text())
        self.cfg.update(hyperv_user='hvadmin', vm_switch='LAN')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / 'guest'
        (Path(str(path) + '.pub')).write_text('ssh-ed25519 ' + base64.b64encode(b'public-test-key').decode() + ' comment\n')
        self.cfg['guest_ssh_key'] = str(path)

    def config_file(self, cfg=None):
        path = Path(self.tmp.name) / 'config.json'
        path.write_text(json.dumps(cfg or self.cfg))
        return path

    def status(self):
        return {node: {'mac': self.cfg['macs'][node], 'state': 'Running', 'vm_id': str(i),
                      'vm_name': 'mongo-hv-' + node, 'ips': [f'192.168.1.{100+i}', 'fe80::123', '169.254.1.2']}
                for i, node in enumerate(lab.NODES, 1)}

    def test_valid_config(self):
        self.assertEqual(lab.read_config(self.config_file())['memory_mb'], 4096)

    def test_refuse_drive_root(self):
        self.cfg['vm_root'] = 'D:\\'
        with self.assertRaises(ValueError): lab.read_config(self.config_file())

    def test_refuse_windows_path_traversal(self):
        self.cfg['vm_root'] = 'D:\\HyperV\\..\\Other'
        with self.assertRaises(ValueError): lab.read_config(self.config_file())

    def test_duplicate_macs_rejected(self):
        self.cfg['macs']['mongo2'] = self.cfg['macs']['mongo1']
        with self.assertRaises(ValueError): lab.read_config(self.config_file())

    def test_dhcp_filters_wrong_network_and_ipv6(self):
        result = lab.pick_addresses(self.cfg, self.status())
        self.assertEqual(result['mongo1']['private_ip'], '192.168.1.101')

    def test_ambiguous_addresses_rejected(self):
        status = self.status(); status['mongo1']['ips'].append('192.168.1.201')
        with self.assertRaises(ValueError): lab.pick_addresses(self.cfg, status)

    def test_no_kvp_address_rejected(self):
        status = self.status(); status['mongo1']['ips'] = []
        with self.assertRaises(ValueError): lab.pick_addresses(self.cfg, status)

    def test_duplicate_ips_rejected(self):
        status = self.status(); status['mongo2']['ips'] = status['mongo1']['ips']
        with self.assertRaises(ValueError): lab.pick_addresses(self.cfg, status)

    def test_manual_reservation_fallback(self):
        status = self.status(); status['mongo1']['ips'] = []
        self.cfg['address_overrides']['mongo1'] = '192.168.1.151'
        self.assertEqual(lab.pick_addresses(self.cfg, status)['mongo1']['private_ip'], '192.168.1.151')

    def test_cloud_seed_uses_dhcp_mac_public_key_no_password(self):
        documents = lab.seed_documents(self.cfg, 'mongo1')
        userdata = json.loads(documents['user-data'].split('\n', 1)[1])
        network = json.loads(documents['network-config'])
        self.assertFalse(userdata['ssh_pwauth'])
        self.assertEqual(userdata['users'][0]['name'], 'labadmin')
        self.assertNotIn('password', userdata)
        self.assertEqual(network['ethernets']['eth0']['match']['macaddress'], '00:15:5d:71:01:01')
        self.assertTrue(network['ethernets']['eth0']['dhcp4'])

    def test_cloud_instance_ids_unique(self):
        a = lab.seed_documents(self.cfg, 'mongo1')['meta-data']
        b = lab.seed_documents(self.cfg, 'mongo1')['meta-data']
        self.assertNotEqual(a, b)

    def test_windows_command_base64_no_shell_interpolation(self):
        payload = {'public_key': "ssh-ed25519 AA== comment $(touch injected) `oops` 'quoted'"}
        encoded = lab.encoded_command(payload)
        command = base64.b64decode(encoded).decode('utf-16le')
        self.assertNotIn('touch injected', command)
        self.assertIn('-RequestBase64', command)
        roundtrip = json.loads(base64.b64decode(command.split("-RequestBase64 '")[1][:-1]))
        self.assertEqual(roundtrip, payload)

    def test_inventory_uses_lan_and_home_arpa(self):
        nodes = lab.pick_addresses(self.cfg, self.status())
        inv = lab.inventory(self.cfg, nodes)
        hosts = inv['all']['children']['mongodb']['hosts']
        self.assertEqual(hosts['mongo2']['ansible_host'], '192.168.1.102')
        self.assertEqual(hosts['mongo2']['mongo_hostname'], 'mongo2.mongodb.home.arpa')

    def test_data_disk_defaults_and_is_sent_to_hyperv(self):
        del self.cfg['data_disk_gb']
        config = lab.read_config(self.config_file())
        self.assertEqual(config['data_disk_gb'], 20)
        self.assertEqual(lab.host_config(config)['data_disk_gb'], 20)

    def test_data_disk_size_bounds(self):
        for bad in (5, 4096, '20'):
            self.cfg['data_disk_gb'] = bad
            with self.assertRaises(ValueError): lab.read_config(self.config_file())

    def test_inventory_passes_data_disk_bytes_and_password_dir(self):
        nodes = lab.pick_addresses(self.cfg, self.status())
        self.cfg['data_disk_gb'] = 20
        variables = lab.inventory(self.cfg, nodes, '/srv/pw')['all']['vars']
        self.assertEqual(variables['data_disk_bytes'], 20 * 1024 ** 3)
        self.assertEqual(variables['root_password_dir'], '/srv/pw')

    def test_password_dir_beside_config(self):
        self.assertEqual(lab.root_password_dir('/var/lib/jenkins/mongodb-hyperv/lab.json'),
                         Path('/var/lib/jenkins/mongodb-hyperv/root-passwords'))

    def test_access_report_lists_ip_user_password(self):
        nodes = lab.pick_addresses(self.cfg, self.status())
        folder = Path(self.tmp.name) / 'pw'
        folder.mkdir()
        for i, node in enumerate(lab.NODES, 1):
            (folder / node).write_text(f'Secret{i}abc\n')
        (folder / 'mongo3').write_text('Secret3abc salt=xyz\n')
        report = lab.access_report(nodes, folder)
        self.assertRegex(report, r'mongo1\s+192\.168\.1\.101\s+root\s+Secret1abc\n')
        self.assertRegex(report, r'mongo3\s+192\.168\.1\.103\s+root\s+Secret3abc\n')
        self.assertNotIn('salt', report)

    def test_access_report_requires_passwords(self):
        nodes = lab.pick_addresses(self.cfg, self.status())
        with self.assertRaises(RuntimeError): lab.access_report(nodes, Path(self.tmp.name) / 'missing')

    def test_plan_lists_destroy_consequence(self):
        plan = {'plan': {'intent':'DESTROY', 'vm_root':r'D:\HyperV\MongoLab', 'nodes':[
            {'vm_name':'mongo-hv-mongo1','operation':'Delete','state':'Running','mac':'00155D710101'}]}}
        self.assertIn('data', lab.print_plan(plan))

    def test_exact_checksum_filename(self):
        path = Path(self.tmp.name) / 'CHECKSUM'
        path.write_text('SHA256 (image.qcow2) = ' + 'a'*64 + '\n')
        self.assertEqual(image.checksum_from_file(path, 'image.qcow2'), 'a'*64)
        with self.assertRaises(ValueError): image.checksum_from_file(path, 'other.qcow2')

if __name__ == '__main__':
    unittest.main()

class ArpFallbackTest(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT/'config/lab.example.json').read_text())
        self.status = {node:{'mac':self.cfg['macs'][node], 'state':'Running', 'ips':[],
                             'vm_id':str(i), 'vm_name':'mongo-hv-'+node}
                       for i,node in enumerate(lab.NODES,1)}
        self.arp = '''IP address HW type Flags HW address Mask Device
192.168.1.37 0x1 0x2 00:15:5d:71:01:01 * eth0
192.168.1.38 0x1 0x2 00:15:5d:71:01:02 * eth0
192.168.1.39 0x1 0x2 00:15:5d:71:01:03 * eth0
192.168.1.50 0x1 0x2 aa:bb:cc:dd:ee:ff * eth0
'''

    def test_mac_matched_addresses_allow_existing_node_repair(self):
        status = lab.with_arp_fallback(self.cfg,self.status,self.arp)
        nodes = lab.pick_addresses(self.cfg,status)
        self.assertEqual(nodes['mongo1']['private_ip'],'192.168.1.37')
        self.assertEqual(nodes['mongo3']['private_ip'],'192.168.1.39')

    def test_unresolved_arp_entries_ignored(self):
        arp = self.arp.replace('192.168.1.37 0x1 0x2','192.168.1.37 0x1 0x0')
        self.assertEqual(lab.arp_addresses(self.cfg,self.status,arp)['mongo1'],[])

    def test_unexpected_host_reported_mac_not_adopted(self):
        self.status['mongo1']['mac']='00155D999999'
        self.assertEqual(lab.arp_addresses(self.cfg,self.status,self.arp)['mongo1'],[])

    def test_existing_kvp_address_not_overridden(self):
        self.status['mongo1']['ips']=['192.168.1.137']
        merged=lab.with_arp_fallback(self.cfg,self.status,self.arp)
        self.assertEqual(merged['mongo1']['ips'],['192.168.1.137'])

    def test_fallback_does_not_modify_original_status(self):
        lab.with_arp_fallback(self.cfg,self.status,self.arp)
        self.assertEqual(self.status['mongo1']['ips'],[])

    def test_seed_uses_udev_start_without_static_enable(self):
        test=LabTest(); test.setUp()
        try:
            seed=lab.seed_documents(test.cfg,'mongo1')
            cloud=json.loads(seed['user-data'].split('\n',1)[1])
            command=cloud['runcmd'][0]
            self.assertEqual(command[:2],['sh','-ec'])
            self.assertIn('udevadm trigger',command[2])
            self.assertNotIn('enable --now',command[2])
        finally: test.tmp.cleanup()
