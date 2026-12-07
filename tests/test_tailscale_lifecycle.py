"""Exercise the compatibility patch against upstream shell scripts with safe stubs."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class TailscaleLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.package = self.root / 'package'
        shutil.copytree(Path('tests/fixtures/tailscale'), self.package)
        patch = Path('patches/luci-app-tailscale-preserve-tunnel-state.patch').resolve()
        subprocess.run(['patch', '--batch', '-p1', '-i', str(patch)], cwd=self.package,
                       capture_output=True, text=True, check=True)
        self.log = self.root / 'commands'

    def run_shell(self, source, commands, mocks=''):
        result = subprocess.run(['sh', '-c', source + '\n' + mocks + '\n' + commands],
                                env={**os.environ, 'TEST_ROOT': str(self.root), 'TEST_LOG': str(self.log)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def init_source(self):
        source = (self.package / 'root/etc/init.d/tailscale').read_text()
        # No test may invoke a host daemon, network reload, or absolute cleanup command.
        daemon = self.root / 'tailscaled'
        daemon.write_text('#!/bin/sh\nprintf "daemon %s\\n" "$*" >> "$TEST_LOG"\n')
        daemon.chmod(0o755)
        source = source.replace('/usr/sbin/tailscaled', str(daemon))
        for service in ['dnsmasq', 'network', 'firewall']:
            source = source.replace('/etc/init.d/' + service, 'record ' + service)
        return source

    def test_repeated_start_preserves_live_routes_and_passes_control_proxy(self):
        mocks = '''
record() { printf '%s\n' "$*" >> "$TEST_LOG"; }
section_enabled() { return 0; }
config_get() {
 case "$3" in
  config_path) eval "$1='$TEST_ROOT/state'";;
  control_proxy) eval "$1='socks5://127.0.0.1:1070'";;
  *) eval "$1=''";;
 esac
}
config_get_bool() { eval "$1=0"; }
procd_open_instance() { :; }
procd_set_param() { record "$@"; }
procd_append_param() { record "$@"; }
procd_close_instance() { :; }
tailscale_helper() { :; }
'''
        self.run_shell(self.init_source(), 'CONFIG_PATH="$TEST_ROOT/runtime"; start_instance settings; start_instance settings', mocks)
        commands = self.log.read_text()
        self.assertNotIn('daemon --cleanup', commands)
        self.assertIn('HTTPS_PROXY=socks5://127.0.0.1:1070', commands)

    def test_stopping_preserves_the_unmanaged_interface(self):
        mocks = '''
record() { printf '%s\n' "$*" >> "$TEST_LOG"; }
tailscale() { printf '%s\n' '{}'; }
uci() {
 record "uci $*"
 case "$*" in
  '-q get network.tailscale.proto') echo none;;
 esac
}
'''
        self.run_shell(self.init_source(), 'CONFIG_PATH="$TEST_ROOT/runtime"; mkdir -p "$CONFIG_PATH"; stop_instance settings', mocks)
        commands = self.log.read_text()
        self.assertNotIn('delete network.tailscale', commands)
        self.assertNotIn('delete network.ts_lan', commands)
        self.assertNotIn('network reload', commands)

    def test_interface_event_does_not_restart_a_running_daemon(self):
        source = (self.package / 'root/etc/hotplug.d/iface/40-tailscale').read_text()
        source = source.replace('/etc/init.d/tailscale', 'test_service')
        source = source.replace('/tmp/tailscale.log', str(self.root / 'hotplug.log'))
        mocks = '''
uci() { echo 1; }
test_service() { printf '%s\n' "$*" >> "$TEST_LOG"; [ "$1" = running ]; }
'''
        self.run_shell(mocks, 'ACTION=ifup; INTERFACE=lan;\n' + source)
        self.assertEqual(self.log.read_text().splitlines(), ['running'])

    def test_patched_scripts_have_valid_shell_syntax(self):
        for script in self.package.rglob('*'):
            if script.is_file():
                result = subprocess.run(['sh', '-n', str(script)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
