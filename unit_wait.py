"""Linux regression: a leader can be a zombie while its service is still finishing."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from gem_r0_lifecycle.model import CoverageManifest, ShutdownPhase, UnitSpec
from gem_r0_lifecycle.supervisor import SessionSupervisor


SERVICE = r"""
import ctypes, os, signal, sys, threading, time
from pathlib import Path
root, result = Path(sys.argv[1]), int(sys.argv[2])
exiting = threading.Event()
def worker():
    if not exiting.wait(5):
        os._exit(91)
    for _ in range(500):
        if Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[0] == 'Z':
            break
        time.sleep(.005)
    else:
        os._exit(92)
    (root / 'zombie').touch()
    time.sleep(.4)
    (root / 'final').write_bytes(b'last write')
    os._exit(result)

libc = ctypes.CDLL(None)
threading.Thread(target=worker).start()
signal.signal(signal.SIGTERM, lambda *_: exiting.set())
(root / 'ready').touch()
if exiting.wait(5):
    libc.pthread_exit(None)
os._exit(93)
"""


@unittest.skipUnless(sys.platform == "linux", "Linux thread-group wait")
class RegisteredStop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / 'source'
        self.root.mkdir()
        control = base / 'agent'
        self.ss = SessionSupervisor(runtime_dir=base / 'ss', state_file=control / 'ss-state.json',
                                    coverage_manifest=CoverageManifest([str(self.root)], str(control)),
                                    scenario="l3_c1")
        self.ss.initialize()
        self.addCleanup(self.ss.shutdown_supervisor)
        with self.ss._lock:
            self.ss.ledger.use_parent_wait()

    def drain_service(self, result, limit=3):
        unit = self.ss.admit_and_spawn(UnitSpec(
            'renderer', [sys.executable, '-c', SERVICE, str(self.root), str(result)],
            os.getuid(), os.getgid(), phase=ShutdownPhase.GRAPHICAL_INFRA, kind='service',
            stop_timeout_s=limit))
        until = time.monotonic() + 4
        while not (self.root / 'ready').exists():
            self.assertLess(time.monotonic(), until, 'service not ready')
            time.sleep(.005)
        started = time.monotonic()
        report = self.ss.run_graceful_drain(phase_timeout_s=4, echild_timeout_s=2)
        elapsed = time.monotonic() - started
        code = unit.exit_code
        self.assertEqual(unit.process.wait(4), result)
        self.assertTrue((self.root / 'zombie').exists())
        self.assertEqual((self.root / 'final').read_bytes(), b'last write')
        launch, = (e for e in self.ss.ledger.entries
                   if e['kind'] == 'launch' and e['instance'] == unit.instance)
        event, = (e for e in self.ss.ledger.entries
                  if e['kind'] == 'exit' and e['origin_ref'] == launch['seq'])
        self.assertEqual(event['raw_status'], result << 8)
        self.assertEqual(event['parent_wait']['expected_raw'], event['raw_status'])
        phase = report['phases']['6_graphical_infra']
        self.assertEqual(len(phase['signals']), 1)
        self.assertTrue(phase['signals'][0]['ok'])
        print('observed_Z', 'elapsed', round(elapsed, 3), 'limit', limit, 'at_return', code,
              'reaped', unit.exit_code, 'result', report.get('error', report['final_state']), flush=True)
        if limit < .4:
            self.assertGreaterEqual(elapsed, limit)
        return report, phase, code

    def test_wait_for_last_thread(self):
        report, phase, code = self.drain_service(0)
        self.assertTrue(report['passed'], report.get('error'))
        self.assertEqual(code, 0)
        self.assertTrue(phase['units'][0]['stopped'])
        self.assertTrue(report['phases']['7_drain_flush']['echild'])

    def test_strict_failure_is_not_timeout(self):
        report, phase, code = self.drain_service(9)
        self.assertFalse(report['passed'])
        self.assertEqual(code, 9)
        self.assertEqual(phase['error'], 'unit_exit_failed:renderer')
        self.assertNotIn('7_drain_flush', report['phases'])

    def test_late_zero_cannot_reverse_timeout(self):
        report, phase, code = self.drain_service(0, .12)
        self.assertIsNone(code)
        self.assertFalse(report['passed'])
        self.assertEqual(phase['error'], 'unit_stop_timeout:renderer')
        self.assertNotIn('7_drain_flush', report['phases'])
