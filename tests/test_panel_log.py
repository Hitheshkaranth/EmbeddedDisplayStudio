"""The Panel log page, driven with a stand-in for the SSH worker."""
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from tools.hmi_deployer import panel_log
from tools.hmi_deployer.panel_log import PanelLogView


class FakeWorker(QObject):
    outputLine = Signal(str)
    error = Signal(str)
    finished = Signal(int)

    def __init__(self, cmd, timeout_s=0, parent=None):
        super().__init__(parent)
        self.cmd, self.timeout_s = cmd, timeout_s
        self.calls = []

    def start(self): self.calls.append("start")
    def cancel(self): self.calls.append("cancel")
    def wait(self, _ms): self.calls.append("wait")


class PanelLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        patcher = mock.patch.object(panel_log, "SshWorker", FakeWorker)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.log = PanelLogView(lambda: ["ssh", "panel"])
        self.addCleanup(self.log.deleteLater)
        self.messages = []
        self.log.message.connect(self.messages.append)

    def shown(self):
        self.log._flush_render()
        return self.log.view.toPlainText().splitlines()

    def test_a_follow_starts_and_stops_with_the_button(self):
        self.log.btn_follow.click()
        worker = self.log._worker
        self.assertEqual((worker.cmd, worker.calls), (["ssh", "panel"], ["start"]))
        self.assertEqual(worker.timeout_s, panel_log.LOG_FOLLOW_TIMEOUT_S)
        self.assertEqual(self.log.btn_follow.text(), "Stop Following")
        self.assertEqual(self.messages, ["Following the panel's journal."])
        self.log.btn_follow.click()
        self.assertEqual(worker.calls, ["start", "cancel", "wait"])
        self.assertIsNone(self.log._worker)
        self.assertEqual(self.log.btn_follow.text(), "Start Following")

    def test_the_filter_reads_history_and_clear_keeps_following(self):
        self.log.toggle()
        worker = self.log._worker
        for line in ("hmi-ui: ready", "hmi-hwd: Modbus lost"):
            worker.outputLine.emit(line)
        self.assertEqual(self.shown(), ["hmi-ui: ready", "hmi-hwd: Modbus lost"])
        self.log.inp_filter.setText("MODBUS")
        self.assertEqual(self.shown(), ["hmi-hwd: Modbus lost"])
        self.log.btn_clear.click()
        self.assertEqual(self.shown(), [])
        self.assertIs(self.log._worker, worker)

    def test_the_buffer_keeps_the_newest_lines(self):
        with mock.patch.object(panel_log, "LOG_BUFFER_LINES", 3):
            for number in range(5):
                self.log._on_line(str(number))
        self.assertEqual(self.shown(), ["2", "3", "4"])

    def test_a_dropped_stream_is_reported_and_its_thread_waited_for(self):
        self.log.toggle()
        worker = self.log._worker
        worker.error.emit("no route to host")
        worker.finished.emit(255)
        self.assertEqual(self.shown(), ["[studio] no route to host",
                                        "[studio] journal stream ended (exit 255)"])
        self.assertIn("wait", worker.calls)
        self.assertIsNone(self.log._worker)
        self.assertEqual(self.log.btn_follow.text(), "Start Following")


if __name__ == "__main__":
    unittest.main()
