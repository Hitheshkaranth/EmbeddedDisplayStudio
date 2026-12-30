"""
tools/hmi_deployer/panel_log.py
Layer: 3 (Host Deployer)
Purpose: the "Panel log" page -- follows the panel's journal over SSH.

Self-contained: it owns its controls, its line buffer and its SSH worker. The
window supplies the command to run and shows the messages it emits.
"""
from typing import Callable, List

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from .ssh import SshWorker

# A journal follow has no natural end: it runs until the user stops it or
# the panel goes away. The watchdog is a backstop against a session that has
# silently died, not an expectation of how long anyone watches logs.
LOG_FOLLOW_TIMEOUT_S = 24 * 60 * 60

# How much journal history to fetch before following.
LOG_HISTORY_LINES = 200

# Lines kept in memory. A panel that logs steadily for a day would grow the
# view without bound; this keeps the most recent window instead.
LOG_BUFFER_LINES = 5000
# Journal lines arriving within this window share one repaint of the view.
LOG_RENDER_DELAY_MS = 50


class PanelLogView(QWidget):
    """Start/stop, filter and clear controls over a view of the journal."""

    #: One line for the Studio's own console.
    message = Signal(str)

    def __init__(self, command_factory: Callable[[], List[str]], parent=None):
        """
        Args:
            command_factory: returns the ssh command that streams the journal.
                Called at each start, so it reads the connection of the moment.
        """
        super().__init__(parent)
        self.setObjectName("panelLogPage")
        self._command_factory = command_factory
        self._worker = None
        self._lines = []
        self._render_pending = False

        self.btn_follow = QPushButton("Start Following")
        self.btn_follow.setProperty("variant", "default")
        self.btn_follow.setProperty("deploymentAction", True)
        self.btn_follow.setFixedHeight(28)
        self.btn_follow.setToolTip("Follow the journal of the panel's loader and hardware daemon")
        self.btn_follow.clicked.connect(self.toggle)

        self.inp_filter = QLineEdit()
        self.inp_filter.setPlaceholderText("Filter (substring, case-insensitive)")
        self.inp_filter.setObjectName("targetDetailInput")
        self.inp_filter.textChanged.connect(self._render)

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.setProperty("variant", "outline")
        self.btn_clear.setProperty("deploymentAction", True)
        self.btn_clear.setFixedHeight(28)
        self.btn_clear.clicked.connect(self.clear)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        controls.addWidget(self.btn_follow)
        controls.addWidget(self.inp_filter, 1)
        controls.addWidget(self.btn_clear)

        self.view = QPlainTextEdit()
        self.view.setObjectName("panelLogView")
        self.view.setReadOnly(True)
        self.view.setPlaceholderText(
            "Not following. Connect to the panel and press Start Following."
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        layout.addLayout(controls)
        layout.addWidget(self.view, 1)

    def toggle(self) -> None:
        """Start or stop following the panel's journal."""
        if self._worker is not None:
            self.stop()
            return

        command = self._command_factory()
        self._lines = []
        self.view.setPlaceholderText("Waiting for the panel...")
        self._render()

        # A follow has no natural end, so the ordinary watchdog would kill it
        # mid-stream. SshWorker is used directly rather than through the
        # window's run_ssh_worker: this must not disable the deploy button,
        # must not touch the link badge, and must not write the journal into
        # the deploy console.
        worker = SshWorker(command, timeout_s=LOG_FOLLOW_TIMEOUT_S, parent=self)
        self._worker = worker
        worker.outputLine.connect(self._on_line)
        worker.error.connect(self._on_error)
        worker.finished.connect(self._on_finished)
        worker.start()

        self.btn_follow.setText("Stop Following")
        self.message.emit("Following the panel's journal.")

    def stop(self) -> None:
        """Cancel the follow, if one is running."""
        worker = self._worker
        if worker is None:
            return
        self._worker = None
        try:
            worker.cancel()
            worker.wait(2000)
        except RuntimeError:
            pass
        self.btn_follow.setText("Start Following")

    def clear(self) -> None:
        """Empty the view without stopping the follow."""
        self._lines = []
        self._render()

    def _on_line(self, line: str) -> None:
        """Keep one journal line, bounded so a long follow cannot grow forever.

        The repaint is coalesced: a follow opens with LOG_HISTORY_LINES at
        once, and rewriting the whole view per line made that burst O(n^2)
        and froze the window for seconds.
        """
        self._lines.append(line)
        if len(self._lines) > LOG_BUFFER_LINES:
            del self._lines[: len(self._lines) - LOG_BUFFER_LINES]
        if not self._render_pending:
            self._render_pending = True
            QTimer.singleShot(LOG_RENDER_DELAY_MS, self._flush_render)

    def _flush_render(self) -> None:
        self._render_pending = False
        self._render()

    def _on_error(self, message: str) -> None:
        """Report a follow that could not run, in the log view itself."""
        self._lines.append(f"[studio] {message}")
        self._render()

    def _on_finished(self, code: int) -> None:
        """The stream ended: the panel dropped, or the user stopped it.

        The thread is waited on before the reference is let go. run() emits
        this as its last act, so it is microseconds from returning -- but
        dropping the last reference inside that window destroys a QThread that
        is still running, and Qt aborts the process when that happens.
        """
        worker = self._worker
        if worker is not None:
            self._lines.append(f"[studio] journal stream ended (exit {code})")
            self._render()
            worker.wait(2000)
        self._worker = None
        self.btn_follow.setText("Start Following")

    def _render(self) -> None:
        """Paint the buffer through the filter, staying pinned to the tail.

        Rewriting the whole document keeps filtering and following the same
        operation: typing a filter re-reads history rather than only applying
        to lines that arrive next.
        """
        needle = self.inp_filter.text().strip().lower()
        lines = (
            [line for line in self._lines if needle in line.lower()]
            if needle else self._lines
        )
        scrollbar = self.view.verticalScrollBar()
        at_tail = scrollbar.value() >= scrollbar.maximum() - 4
        self.view.setPlainText("\n".join(lines))
        if at_tail:
            scrollbar.setValue(scrollbar.maximum())
