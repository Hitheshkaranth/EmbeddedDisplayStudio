"""The deploy sequence, driven end to end against a fake panel.

No window and no SSH: the transport records each step and the test answers it.
Reading the imports and packing the bundle are the real workers.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from tools.hmi_deployer.deploy_flow import DeployFlow  # noqa: E402
from tools.hmi_deployer.deploy_progress import DeployProgress  # noqa: E402
from tools.hmi_deployer.panel_transport import Connection, PanelTransport  # noqa: E402

PANEL = Connection("10.0.0.7", "root", 2200, "key")
OTHER = Connection("10.0.0.8", "root", 22, "key")


class FakeTransport(PanelTransport):
    """Records the steps it is asked to run; `answer` ends the oldest one."""

    def __init__(self):
        super().__init__()
        self.steps = []

    def run(self, cmd, desc, callback=None, line_hook=None, **_):
        self.steps.append((desc, cmd, callback, line_hook))

    def upload(self, cmd, local_path, total_bytes, desc, callback=None, **_):
        self.steps.append((desc, cmd, callback, None))

    def answer(self, code=0, lines=()):
        desc, cmd, callback, line_hook = self.steps.pop(0)
        for line in lines:
            self.record_line(line)
            if line_hook:
                line_hook(line)
        callback(code)
        return desc, " ".join(cmd)


class DeployFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.bundle = tempfile.mkdtemp(prefix="hmi-flow-")
        self.addCleanup(shutil.rmtree, self.bundle, ignore_errors=True)
        with open(os.path.join(self.bundle, "Main.qml"), "w", encoding="utf-8") as handle:
            handle.write("import QtQuick\nItem {}\n")
        self.manifest = {"name": "flow-test", "version": "1.0.0", "runtime": "qml",
                         "entry": "Main.qml", "display": {"width": 800, "height": 480}}
        with open(os.path.join(self.bundle, "manifest.json"), "w", encoding="utf-8") as handle:
            json.dump(self.manifest, handle)

        self.transport = FakeTransport()
        self.progress = DeployProgress()
        self.flow = DeployFlow(self.transport, self.progress)
        self.addCleanup(self.flow.discard_packaging_dir)
        self.addCleanup(self.flow.shutdown)
        self.lines, self.ended = [], []
        self.flow.message.connect(self.lines.append)
        self.flow.stopped.connect(lambda: self.ended.append("stopped"))
        self.flow.settled.connect(lambda: self.ended.append("settled"))

    def start(self, connection=PANEL):
        self.flow.start(self.bundle, self.manifest, connection)

    def until_step(self, desc):
        """Let the host-side workers run until the panel is asked for `desc`."""
        deadline = time.monotonic() + 30
        while not self.transport.steps and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(self.transport.steps, f"never reached {desc}: {self.lines}")
        self.assertEqual(self.transport.steps[0][0], desc, self.lines)

    def reach_install(self):
        """Run up to the installer; returns the name of the release sent."""
        self.start()
        self.until_step("Upload")
        self.transport.answer()
        self.assertEqual(self.transport.answer()[0], "SCP sha256")
        command = " ".join(self.transport.steps[0][1])
        self.assertIn("hmi-install install", command)
        return command.split("/tmp/hmi_upload/")[1].split(".tar.gz")[0]

    def test_a_deploy_runs_every_step_and_cleans_up(self):
        self.reach_install()
        packaging_dir = self.flow._packaging_dir
        self.assertTrue(os.path.isdir(packaging_dir))
        self.transport.answer(0, ["STEP install-start ok", "STEP install-complete ok"])
        self.assertEqual([self.progress.steps.state(i) for i in range(4)], ["done"] * 4)
        self.assertEqual(self.ended, ["settled"])
        self.assertFalse(self.flow.active)
        self.assertFalse(os.path.exists(packaging_dir))

    def test_a_failed_upload_ends_the_deploy_and_names_the_cause(self):
        self.start()
        self.until_step("Upload")
        self.transport.answer(255, ["ssh: connect to host 10.0.0.7: timed out"])
        self.assertTrue(self.progress.failed)
        self.assertIn("timed out", self.progress.stage.text())
        self.assertEqual(self.ended, ["stopped"])
        self.assertFalse(self.flow.active)
        self.assertEqual(self.transport.steps, [])

    def test_a_failed_checksum_ends_the_deploy(self):
        self.start()
        self.until_step("Upload")
        self.transport.answer()
        self.assertTrue(self.flow.active, "still going between two steps")
        self.transport.answer(1)
        self.assertEqual(self.ended, ["stopped"])
        self.assertFalse(self.flow.active)

    def test_a_failing_installer_step_is_named(self):
        self.reach_install()
        self.transport.answer(1, ["STEP verify-sha256 fail mismatch"])
        self.assertIn("Verifying checksum failed: mismatch", self.progress.stage.text())
        self.assertEqual(self.ended, ["settled"])

    def test_a_cut_off_install_that_landed_counts_as_deployed(self):
        release = self.reach_install()
        self.transport.answer(-1)
        self.assertTrue(self.progress.failed)
        self.assertTrue(self.flow.active, "the panel has yet to say what happened")
        desc, command = self.transport.answer(
            0, [f"HMI_CURRENT={release}", "HMI_RECOVER=ok"])
        self.assertEqual(desc, "Recover")
        self.assertIn("10.0.0.7", command)
        self.assertFalse(self.progress.failed)
        self.assertEqual(self.ended, ["settled"])

    def test_a_cut_off_install_that_was_rolled_back_stays_failed(self):
        self.reach_install()
        self.transport.answer(-1)
        self.transport.answer(0, ["HMI_CURRENT=older", "HMI_RECOVER=rollback"])
        self.assertTrue(self.progress.failed)
        self.assertIn("rolled back", self.progress.stage.text())

    def test_a_late_step_does_not_report_on_the_deploy_that_replaced_it(self):
        self.reach_install()
        first_dir = self.flow._packaging_dir
        late = self.transport.steps.pop(0)
        self.start(OTHER)
        self.until_step("Upload")
        second_dir = self.flow._packaging_dir

        late[2](1)

        self.assertFalse(self.progress.failed)
        self.assertEqual(self.ended, [])
        self.assertTrue(self.flow.active)
        self.assertFalse(os.path.exists(first_dir))
        self.assertTrue(os.path.isdir(second_dir))
        self.assertIn("10.0.0.8", self.transport.answer()[1])


class PanelTransportTests(unittest.TestCase):
    """The real worker threads, on a local command instead of ssh."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_a_command_reports_its_lines_then_its_end_then_calls_back(self):
        transport = PanelTransport()
        self.addCleanup(transport.shutdown)
        events, lines = [], []
        transport.started.connect(lambda: events.append("started"))
        transport.commandFinished.connect(lambda desc, code: events.append((desc, code)))
        transport.run([sys.executable, "-c", "print('hello'); raise SystemExit(3)"],
                      "Probe", lambda code: events.append(("callback", code)),
                      line_hook=lines.append)
        self.assertEqual(len(transport.workers), 1)
        deadline = time.monotonic() + 30
        while len(events) < 3 and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertEqual(events, ["started", ("Probe", 3), ("callback", 3)])
        self.assertEqual([line.strip() for line in lines], ["hello"])
        self.assertEqual(transport.last_line, "hello")
        self.assertEqual(transport.workers, [])
        self.assertIn("exit 3", transport.describe_failure("the probe", 3))


if __name__ == "__main__":
    unittest.main()
