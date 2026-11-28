import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from network_discovery import ADB, REMOTE, TLS, TvChoice, find_tvs, tv_choices


class NetworkDiscoveryTests(unittest.TestCase):
    def test_tv_announcement_does_not_claim_adb_is_available(self):
        choices = tv_choices([('192.168.1.22', REMOTE, 6466, 'Living room')], ())
        self.assertEqual(choices, (TvChoice('192.168.1.22', 'Living room'),))

    def test_adb_records_merge_with_tv_name_and_deduplicate_addresses(self):
        choices = tv_choices([
            ('192.168.1.22', REMOTE, 6466, 'Living room'),
            ('192.168.1.22', TLS, 37541, 'ADB serial'),
            ('192.168.1.22', ADB, 5555, ''),
            ('192.168.1.23', REMOTE, 6466, 'Bedroom'),
            ('192.168.1.23', '_adb-tls-pairing._tcp.local.', 36219, ''),
            ('192.168.1.24', ADB, 0, ''),
        ], ('192.168.1.22:37541', '192.168.1.25:5555'))
        self.assertEqual(choices, (
            TvChoice('192.168.1.22:37541', 'Living room', True),
            TvChoice('192.168.1.22:5555', 'Living room', True),
            TvChoice('192.168.1.25:5555', '', True),
            TvChoice('192.168.1.23', 'Bedroom'),
        ))

    def test_formats_ipv6_adb_and_ignores_unusable_addresses(self):
        choices = tv_choices([
            ('fd00::47', TLS, 38781, ''),
            ('fe80::1', TLS, 38781, ''),
            ('ff02::1', ADB, 5555, ''),
            ('::1', ADB, 5555, ''),
            ('127.0.0.1', REMOTE, 6466, 'Local'),
            ('0.0.0.0', REMOTE, 6466, 'Unknown'),
        ], ())
        self.assertEqual(choices, (TvChoice('[fd00::47]:38781', '', True),))

    def test_adb_advertisements_survive_unavailable_dns_sd(self):
        adb = Mock()
        adb.run.return_value = 'box _adb._tcp 192.168.1.22:5555'
        with patch.dict(sys.modules, {'zeroconf': None}):
            choices = find_tvs(adb)
        adb.run.assert_called_once_with('mdns', 'services', target=False, timeout=10)
        self.assertEqual(choices, (TvChoice('192.168.1.22:5555', '', True),))

    def test_tv_announcements_survive_adb_timeout(self):
        adb = Mock()
        adb.run.side_effect = subprocess.TimeoutExpired('adb mdns services', 10)
        zeroconf = Mock()
        zeroconf.Error = RuntimeError
        resolved = [('192.168.1.22', REMOTE, 6466, 'Living room')]
        with patch.dict(sys.modules, {'zeroconf': zeroconf}), \
                patch('network_discovery.local_services', new_callable=AsyncMock, return_value=resolved):
            choices = find_tvs(adb)
        self.assertEqual(choices, (TvChoice('192.168.1.22', 'Living room'),))
