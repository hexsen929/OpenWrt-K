import json
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


class DnsChainDefaultsTests(unittest.TestCase):
    def test_shipped_defaults_digest_and_upgrade_preservation_cover_the_chain(self):
        source = Path('files/etc/AdGuardHome.yaml').read_bytes()
        expected = Path('files/usr/share/cmzj/AdGuardHome-default.sha256').read_text().split()[0]
        self.assertEqual(hashlib.sha256(source).hexdigest(), expected)
        self.assertEqual(yaml.safe_load(source)['dns']['upstream_dns'], ['127.0.0.1:5335'])
        keep = Path('packages/luci-app-openwrt-k-update/root/lib/upgrade/keep.d/openwrt-k').read_text()
        for path in ['/etc/AdGuardHome*.yaml', '/etc/config/mosdns', '/etc/config/passwall', '/etc/mosdns/']:
            self.assertIn(path, keep.splitlines())

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'etc/config').mkdir(parents=True)
        (self.root / 'etc/init.d').mkdir()
        awk = self.root / 'usr/share/openwrt-k/adguard-dns-chain.awk'
        awk.parent.mkdir(parents=True)
        shutil.copyfile('files/usr/share/openwrt-k/adguard-dns-chain.awk', awk)
        self.state = self.root / 'state.json'
        self.log = self.root / 'service.log'
        self.data = {
            'network.lan.ipaddr': '192.168.100.1/24',
            'mosdns.config.enabled': '0',
            'mosdns.config.configfile': '/var/etc/mosdns.json',
            'mosdns.config.listen_port': '5335',
            'mosdns.config.redirect': '1',
            'mosdns.config.local_dns': ['223.5.5.5', '223.6.6.6'],
            'mosdns.config.remote_dns': ['https://private.example/dns-query', 'tls://1.1.1.1'],
            'mosdns.config.remote_socks5': '127.0.0.1:1170',
            'dhcp.@dnsmasq[0].port': '53',
            'dhcp.lan.dhcp_option': ['3,192.168.100.1', '6,8.8.8.8', '42,192.168.100.4'],
            'passwall.@global[0].enabled': '1',
            'passwall.@global[0].node': 'user-shunt-node',
            'passwall.user-node.password': 'unchanged-node-secret',
            'passwall.@global[0].remote_dns': '127.0.0.1:53',
            'passwall.@global[0].dns_redirect': '1',
        }
        self.binary_dir = self.root / 'bin'
        self.binary_dir.mkdir()
        uci = self.binary_dir / 'uci'
        uci.write_text('#!' + sys.executable + '\n' + '''
import json, os, sys
from pathlib import Path
p=Path(os.environ['TEST_UCI_STATE'])
d=json.loads(p.read_text())
a=[s for s in sys.argv[1:] if s!='-q']
op=a[0]
if op=='get':
 if a[1] not in d: sys.exit(1)
 value=d[a[1]]
 print(' '.join(value) if isinstance(value,list) else value)
elif op in ('set','add_list','del_list'):
 key, value=a[1].split('=',1)
 if op=='set':d[key]=value
 else:
  values=d.get(key,[])
  if not isinstance(values,list): values=[values]
  if op=='add_list': values.append(value)
  else: values=[v for v in values if v!=value]
  d[key]=values
 p.write_text(json.dumps(d))
elif op=='commit': pass
else: raise RuntimeError(a)
''')
        uci.chmod(0o755)
        for name in ['AdGuardHome', 'mosdns', 'dnsmasq', 'passwall']:
            path = self.root / 'etc/init.d' / name
            path.write_text('#!/bin/sh\nprintf "%s %s\\n" "' + name + '" "$*" >> "$TEST_SERVICE_LOG"\n')
            path.chmod(0o755)
        for name in ['dhcp', 'mosdns', 'AdGuardHome', 'passwall']:
            (self.root / 'etc/config' / name).write_text('original-' + name + '\n')
        self.original_yaml = {
            'http': {'address': '0.0.0.0:3000'},
            'users': [{'name': 'admin', 'password': 'unchanged-password-hash'}],
            'dns': {
                'port': 53, 'upstream_dns': ['223.5.5.5', '[/cn/]114.114.114.114'],
                'upstream_dns_file': '/etc/old-dns-list', 'fallback_dns': ['8.8.8.8'],
                'cache_size': 999, 'rewrites': [{'domain': 'my.lan', 'answer': '192.168.100.1'}],
            },
            'filters': [{'enabled': True, 'url': 'https://example/filter.txt', 'id': 1}],
            'user_rules': ['@@||allow.example^', '||ad.example^'],
            'filtering': {'filtering_enabled': True, 'protection_enabled': True},
        }
        self.config = self.root / 'etc/AdGuardHome.yaml'
        # AdGuard Home indents keys by two spaces and list items by four spaces.
        self.config.write_text('''http:
  address: 0.0.0.0:3000
users:
  - name: admin
    password: unchanged-password-hash
dns:
  port: 53
  upstream_dns:
    - 223.5.5.5
    - "[/cn/]114.114.114.114"
  upstream_dns_file: /etc/old-dns-list
  fallback_dns:
    - 8.8.8.8
  cache_size: 999
  rewrites:
    - domain: my.lan
      answer: 192.168.100.1
filters:
  - enabled: true
    url: https://example/filter.txt
    id: 1
user_rules:
  - "@@||allow.example^"
  - "||ad.example^"
filtering:
  filtering_enabled: true
  protection_enabled: true
''')
        self.state.write_text(json.dumps(self.data))

    def run_migration(self):
        return subprocess.run(['sh', 'files/usr/libexec/openwrt-k-dns-chain'], capture_output=True, text=True,
                              env={**os.environ, 'OPENWRT_K_DNS_ROOT': str(self.root),
                                   'TEST_UCI_STATE': str(self.state), 'TEST_SERVICE_LOG': str(self.log),
                                   'PATH': str(self.binary_dir) + ':' + os.environ['PATH']})

    def assert_chain(self):
        config = yaml.safe_load(self.config.read_text())
        self.assertEqual(config['dns']['port'], 53)
        self.assertEqual(config['dns']['upstream_dns'], ['127.0.0.1:5335'])
        self.assertEqual(config['dns']['upstream_dns_file'], '')
        self.assertEqual(config['dns']['fallback_dns'], [])
        for field in ['users', 'filters', 'user_rules', 'filtering']:
            self.assertEqual(config[field], self.original_yaml[field])
        self.assertEqual(config['dns']['rewrites'], self.original_yaml['dns']['rewrites'])
        state = json.loads(self.state.read_text())
        self.assertEqual(state['mosdns.config.enabled'], '1')
        self.assertEqual(state['mosdns.config.listen_port'], '5335')
        self.assertEqual(state['dhcp.@dnsmasq[0].port'], '5353')
        self.assertEqual(state['passwall.@global[0].remote_dns'], '127.0.0.1:5335')
        self.assertEqual(state['passwall.@global[0].direct_dns'], '127.0.0.1:5335')
        self.assertEqual(state['passwall.@global[0].dns_redirect'], '0')
        self.assertEqual(state['passwall.@global[0].node'], 'user-shunt-node')
        self.assertEqual(state['passwall.user-node.password'], 'unchanged-node-secret')
        self.assertEqual(state['mosdns.config.remote_dns'], self.data['mosdns.config.remote_dns'])
        self.assertEqual(state['mosdns.config.remote_socks5'], self.data['mosdns.config.remote_socks5'])
        self.assertEqual(state['mosdns.config.local_dns'], self.data['mosdns.config.local_dns'])
        self.assertEqual(state['dhcp.lan.dhcp_option'], ['3,192.168.100.1', '42,192.168.100.4', '6,192.168.100.1'])

    def test_preserved_upgrade_migrates_only_topology_and_keeps_user_data(self):
        result = self.run_migration()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_chain()
        backups = list((self.root / 'etc/openwrt-k').glob('dns-chain-backup.*'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(yaml.safe_load((backups[0] / 'AdGuardHome.yaml').read_text()), self.original_yaml)

    def test_fresh_image_enables_mosdns_even_when_its_upstream_defaults_already_exist(self):
        self.config.write_text(Path('files/etc/AdGuardHome.yaml').read_text())
        result = self.run_migration()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(self.state.read_text())
        self.assertEqual(state['mosdns.config.enabled'], '1')
        self.assertEqual(state['mosdns.config.redirect'], '0')
        self.assertEqual(state['mosdns.config.local_dns_redirect'], '0')
        self.assertEqual(yaml.safe_load(self.config.read_text())['dns']['upstream_dns'], ['127.0.0.1:5335'])

    def test_second_run_leaves_the_working_chain_and_services_untouched(self):
        first = self.run_migration()
        self.assertEqual(first.returncode, 0, first.stderr)
        files = {p: p.read_bytes() for p in [self.config, self.state, self.log]}
        second = self.run_migration()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual({p: p.read_bytes() for p in files}, files)
        self.assertEqual(len(list((self.root / 'etc/openwrt-k').glob('dns-chain-backup.*'))), 1)

    def test_unrecognized_yaml_and_custom_mosdns_are_not_overwritten(self):
        for invalid in ['dns: {}\n', 'http:\n  address: localhost:3000\n']:
            self.config.write_text(invalid)
            before = self.state.read_bytes()
            result = self.run_migration()
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.config.read_text(), invalid)
            self.assertEqual(self.state.read_bytes(), before)
        self.data['mosdns.config.configfile'] = '/etc/mosdns/custom.yaml'
        self.state.write_text(json.dumps(self.data))
        result = self.run_migration()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('自定义配置文件', result.stderr)
        self.assertFalse(self.log.exists())

    def test_disabled_passwall_stays_disabled(self):
        self.data['passwall.@global[0].enabled'] = '0'
        self.state.write_text(json.dumps(self.data))
        result = self.run_migration()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.state.read_text())['passwall.@global[0].enabled'], '0')
        self.assertNotIn('passwall restart', self.log.read_text())


if __name__ == '__main__':
    unittest.main()
