import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from ide_v2_fixture import make_project
from designer.ide.modbus_map import generate_map, apply_map, write_hwd
from designer.ide.modbus_check import check_project, fingerprint
from designer.ide.project_handoff import deployment_issues


class ToolchainTests(unittest.TestCase):
    def test_simulated_output_starts_off_and_holds_until_commanded(self):
        from daemon.plc_sim import Plc
        plc = Plc({'mb.pump': {'kind': 'coil', 'address': 0, 'type': 'bool', 'writable': True}})
        self.assertEqual(plc.read('coil', 0), 0)
        plc.write('coil', 0, [1])
        self.assertEqual(plc.read('coil', 0), 1)

    def test_new_modbus_project_has_no_implicit_physical_io(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_hwd(directory, generate_map(make_project(), '192.0.2.1'))
            config = json.loads(Path(path).read_text())
            self.assertEqual(config['gpio'], {})
            self.assertEqual(config['adc'], {})
            self.assertNotIn('uart', config)

    def test_simulator_respects_engineering_range_and_scale(self):
        from unittest.mock import patch
        from daemon.plc_sim import Plc
        plc = Plc({})
        with patch('daemon.plc_sim.time.monotonic', return_value=plc.t0 + 10):
            raw = plc.ramp_raw({'type': 'float32', 'scale': .1, 'sim_min': 0, 'sim_max': 10}, 0)
        self.assertEqual(raw, 100)

    def test_image_brief_survives_closing_the_designer(self):
        from types import SimpleNamespace
        from designer.ide.project_handoff import save_design_context
        with tempfile.TemporaryDirectory() as directory:
            image = SimpleNamespace(data='aW1hZ2U=', name='reference.png', mime='image/png')
            save_design_context(directory, 'A pump control panel', [image])
            folder = Path(directory) / '.studio' / 'design'
            brief = json.loads((folder / 'brief.json').read_text())
            self.assertEqual(brief['brief'], 'A pump control panel')
            self.assertEqual((folder / brief['references'][0]['file']).read_bytes(), b'image')

    def test_mapping_survives_repeated_generation_and_output_actions(self):
        project = make_project()
        mapping = generate_map(project, '192.0.2.1')
        self.assertIn('mb.do.horn', mapping['modbus']['tags'])
        self.assertTrue(mapping['modbus']['tags']['mb.do.pump']['writable'])
        self.assertEqual(mapping['modbus']['tags']['mb.do.pump']['kind'], 'coil')
        apply_map(project, mapping)
        self.assertEqual(generate_map(project, '192.0.2.1')['modbus'], mapping['modbus'])
        actions = [a for p in project.pages for w in p.walk() for action in w.actions.values() for a in action.all()]
        self.assertTrue(all(a.tag.startswith('mb.') for a in actions if a.kind in ('write', 'pulse')))

    def test_existing_carrier_configuration_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hwd.json'
            path.write_text(json.dumps({'daemon': {'cmd_port': 5123}, 'gpio': {'custom': 1}}))
            write_hwd(directory, generate_map(make_project(), '192.0.2.1'))
            config = json.loads(path.read_text())
            self.assertEqual(config['gpio'], {'custom': 1})
            self.assertEqual(config['daemon']['cmd_port'], 5123)

    def test_failed_rerun_removes_old_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project().save(str(root / 'project.edsui'))
            (root / 'hwd.json').write_text('{"modbus":{"tags":{}}}')
            (root / '.studio').mkdir()
            report = root / '.studio/modbus-test.json'
            report.write_text('{"status":"passed"}')
            with self.assertRaises(ValueError):
                check_project(directory)
            self.assertFalse(report.exists())

    def test_real_tcp_simulator_daemon_reads_and_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            project = make_project()
            mapping = generate_map(project, '192.0.2.1')
            mapping['modbus']['tags']['mb.test.output'] = {
                'kind': 'holding', 'address': 100, 'type': 'float32',
                'word_order': 'little', 'writable': True, 'scale': 0.5, 'offset': 2}
            apply_map(project, mapping)
            project.save(str(Path(directory) / 'project.edsui'))
            path = Path(write_hwd(directory, mapping, template=''))
            original = path.read_bytes()
            report = check_project(directory)
            self.assertEqual(report['status'], 'passed')
            self.assertEqual(set(report['tags']), set(mapping['modbus']['tags']))
            self.assertEqual(set(report['writes']), {'mb.do.pump', 'mb.do.horn', 'mb.test.output'})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(report['fingerprint'], fingerprint(directory))
            self.assertEqual(deployment_issues(directory), [])
            project.name = 'changed-after-test'
            project.save(str(Path(directory) / 'project.edsui'))
            self.assertTrue(deployment_issues(directory))


if __name__ == '__main__':
    unittest.main()
