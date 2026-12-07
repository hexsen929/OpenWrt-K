import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class ProxyCoexistenceTests(unittest.TestCase):
    def test_loopback_exception_is_narrow_and_idempotent(self):
        script = Path('files/usr/libexec/openwrt-k-passwall-tailscale').read_text()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log, state = root / 'log', root / 'state'
            nft = root / 'nft'
            nft.write_text('''#!/bin/sh
case "$*" in
 'list chain inet passwall PSW_RULE') [ "$ABSENT" != 1 ] ;;
 'list chain ip filter ts-input') [ ! -f "$STATE" ] || echo openwrt-k-pw-loopback ;;
 insert*) printf '%s\n' "$*" >> "$LOG"; touch "$STATE" ;;
 *) exit 1 ;;
esac
''')
            nft.chmod(0o755)
            env = {**os.environ, 'PATH': str(root) + ':' + os.environ['PATH'], 'LOG': str(log), 'STATE': str(state)}
            for _ in range(2):
                subprocess.run(['sh', '-c', script], env=env, check=True)
            calls = log.read_text().splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn('iifname "lo"', calls[0])
            self.assertIn('meta mark 0x50005731', calls[0])
            self.assertIn('counter return', calls[0])
            state.unlink()
            subprocess.run(['sh', '-c', script], env={**env, 'ABSENT': '1'}, check=True)
            self.assertEqual(log.read_text().splitlines(), calls)

    def test_mosdns_proxy_is_optional_and_only_applies_to_remote_upstreams(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree('tests/fixtures/mosdns', root / 'package')
            patch = Path('patches/luci-app-mosdns-remote-socks5.patch').resolve()
            subprocess.run(['patch', '--batch', '-p1', '-i', str(patch)], cwd=root / 'package', capture_output=True, check=True)
            source = (root / 'package/root/etc/init.d/mosdns').read_text()
            local = source.split('# plugin: forward_local\n', 1)[1].split('# plugin: forward_remote\n', 1)[0]
            self.assertNotIn('remote_socks5', local)
            remote = source.split('# plugin: forward_remote\n', 1)[1].split('# plugin: forward_remote_upstream\n', 1)[0]
            stubs = '''
json_add_object() { :; }
json_close_object() { :; }
json_add_array() { :; }
json_close_array() { :; }
json_add_int() { :; }
json_add_boolean() { :; }
json_add_string() { printf '%s=%s\n' "$1" "$2"; }
'''
            for proxy in ['', '127.0.0.1:1070']:
                command = stubs + '\nremote_dns="tls://1.1.1.1"\nremote_socks5="' + proxy + '"\n' + remote
                result = subprocess.run(['sh', '-c', command], capture_output=True, text=True, check=True)
                self.assertEqual('socks5=' in result.stdout, bool(proxy))
                self.assertIn('addr=tls://1.1.1.1', result.stdout)

    def test_modern_passwall_node_configuration_is_preserved(self):
        source = Path('files/etc/uci-defaults/zzz-chenmozhijin-passwall').read_text()
        function = 'has_custom_passwall_config() {' + source.split('has_custom_passwall_config() {', 1)[1].split('\n}\n', 1)[0] + '\n}\n'
        for modern, legacy, expected in [('current-node', '', 0), ('', 'legacy-node', 0), ('', '', 1)]:
            stubs = '''
uci() {
 case "$*" in
  *'.node') printf '%s' "$MODERN" ;;
  *'.tcp_node') printf '%s' "$LEGACY" ;;
 esac
}
'''
            result = subprocess.run(['sh', '-c', stubs + function + '\nhas_custom_passwall_config'],
                                    env={**os.environ, 'MODERN': modern, 'LEGACY': legacy}, capture_output=True)
            self.assertEqual(result.returncode, expected)


if __name__ == '__main__':
    unittest.main()
