import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mopu.doctor import parse_phone_pause, report
from mopu.primary_display import PROVIDER


def bundle(**fields):
    return 'Result: Bundle[{result=' + json.dumps(fields) + '}]\r\n'


class PhonePauseParsing(unittest.TestCase):
    def test_distinguishes_sources_even_when_heartbeat_is_fresh(self):
        for source in ('manual', 'stale', 'manual_and_stale', 'legacy', 'legacy_and_stale'):
            with self.subTest(source=source):
                self.assertEqual(
                    parse_phone_pause(bundle(all_paused=True, all_pause_source=source, stale=False)),
                    {'all_paused': True, 'source': source, 'stale': False},
                )

    def test_old_incident_is_not_assumed_automatic(self):
        raw = bundle(all_paused=True, stale=True, screens=[])
        self.assertEqual(parse_phone_pause(raw),
                         {'all_paused': True, 'source': 'unknown', 'stale': True})

    def test_empty_registry_can_be_stale_without_a_pause(self):
        raw = bundle(all_paused=False, all_pause_source='none', stale=True, screens=[])
        self.assertEqual(parse_phone_pause(raw),
                         {'all_paused': False, 'source': 'none', 'stale': True})

    def test_refuses_invalid_wrapper_or_pause_field(self):
        for raw in ('Result: Bundle[{error=denied}]', bundle(all_paused='false'),
                    bundle(connected=True), bundle(all_paused=True)[:-4]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_phone_pause(raw)
        self.assertEqual(parse_phone_pause(bundle(all_paused=True, all_pause_source=[]))['source'], 'unknown')


class DoctorPhonePause(unittest.TestCase):
    def run_doctor(self, raw, *, marker=None, serial_present=True):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root)
            (state / 'config.json').write_text(json.dumps({'adb': 'fixture-adb', 'serial': 'fixture-usb'}))
            if marker:
                (state / marker).write_text('{}')
            listing = 'fixture-usb device usb:fixture\n' if serial_present else 'fixture-usb unauthorized\n'
            outputs = {('devices', '-l'): listing,
                       ('content', 'call', '--uri', PROVIDER, '--method', 'status'): raw,
                       ('dumpsys', 'power'): 'mWakefulness=Awake',
                       ('dumpsys', 'window', 'policy'): '',
                       ('settings', 'get', 'global', 'stay_on_while_plugged_in'): '2',
                       ('dumpsys', 'trust'): ''}
            def adb(argv, **kwargs):
                self.assertEqual(argv[0], 'fixture-adb')
                args = tuple(argv[1:])
                if args[0] != 'devices':
                    self.assertEqual(args[:3], ('-s', 'fixture-usb', 'shell'))
                    args = args[3:]
                output = outputs[args]
                if isinstance(output, Exception):
                    raise output
                return subprocess.CompletedProcess(argv, 0, stdout=output)
            runner = Mock(side_effect=adb)
            with patch('mopu.doctor.ping', return_value=True):
                result = report(state, runner=runner, broker=lambda _: {'device': {'connected': True}}, home=state)
            return result, runner

    def test_reports_manual_and_legacy_pause_with_handback_even_without_screens(self):
        for source in ('manual', 'manual_and_stale', 'legacy', None):
            with self.subTest(source=source):
                result, runner = self.run_doctor(bundle(all_paused=True, all_pause_source=source, screens=[]))
                self.assertFalse(result['ready'])
                self.assertEqual(result['phone_pause']['source'], source or 'unknown')
                self.assertIn('副屏实验台」，点「交还全部」', result['rows']['手机端全部暂停'])
                reads = [call.args[0] for call in runner.call_args_list if 'content' in call.args[0]]
                self.assertEqual([argv[-1] for argv in reads], ['status'])

    def test_automatic_pause_describes_scope_and_clear(self):
        result, _ = self.run_doctor(bundle(all_paused=True, all_pause_source='stale', stale=True))
        detail = result['rows']['手机端全部暂停']
        self.assertFalse(result['ready'])
        self.assertIn('仅当时的副屏', detail)
        self.assertIn('旧副屏关闭后自动解除', detail)
        self.assertNotIn('交还全部', detail)

    def test_empty_stale_and_provider_failure_are_not_reported_as_paused(self):
        empty, _ = self.run_doctor(bundle(all_paused=False, stale=True, screens=[]))
        self.assertTrue(empty['ready'])
        self.assertIn('未全部暂停', empty['rows']['手机端全部暂停'])
        failed, _ = self.run_doctor(subprocess.TimeoutExpired('adb', 3))
        self.assertIsNone(failed['phone_pause']['all_paused'])
        self.assertIn('未知', failed['rows']['手机端全部暂停'])
        self.assertIn('USB 常亮', failed['rows']['亮屏 / 锁屏 / 插线常亮 / 可信设备'])

    def test_skips_provider_if_usb_unauthorized_or_transport_held(self):
        for options in ({'serial_present': False}, {'marker': 'transport-fault.json'},
                        {'marker': 'maintenance-paused.json'}):
            with self.subTest(options=options):
                result, runner = self.run_doctor('', **options)
                self.assertIsNone(result['phone_pause']['all_paused'])
                self.assertEqual([call.args[0][1:] for call in runner.call_args_list], [['devices', '-l']])
