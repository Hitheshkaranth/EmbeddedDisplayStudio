"""
tools/hmi_deployer/deploy_progress.py
Layer: 3 (Host Deployer)
Purpose: what a deploy shows on the Release card -- the four steps, the bar and
         the stage line under it.

It knows nothing about SSH or packaging: DeployFlow tells it what happened.
"""
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QProgressBar, QVBoxLayout, QWidget

from .deploy_steps import DeploySteps

# ---- Deploy progress model --------------------------------------------------
# Percentages are apportioned by how long each phase actually takes, not by how
# many phases there are: on any real bundle the upload dominates everything
# else, so a bar that gave each step equal weight would sit at 40% for minutes
# and then sprint. Upload progress is exact (bytes sent); the install phase is
# advanced by the installer's own STEP lines.
PROGRESS_PACKAGED = 6
PROGRESS_UPLOAD_START = 8
PROGRESS_UPLOAD_END = 72
PROGRESS_INSTALL_START = 75


class DeployProgress(QWidget):
    """The steps and the bar, moved together so they can never disagree."""

    #: Whether a deploy is under way, for effects drawn elsewhere.
    activeChanged = Signal(bool)
    #: The deploy failed, with the reason now on screen.
    failedWith = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        # Set once a deploy has failed, so later steps cannot paint over it.
        self.failed = False

        self.steps = DeploySteps()

        # A deploy spends most of its wall clock inside one silent scp, so
        # without this the tool looks frozen for minutes on a large bundle --
        # which has been reported as a hang more than once. The fixed slot
        # keeps the card's height steady while it fills.
        slot = QWidget()
        slot.setObjectName("deploymentProgressSlot")
        slot.setFixedHeight(46)
        slot_layout = QVBoxLayout(slot)
        slot_layout.setContentsMargins(0, 0, 0, 0)
        slot_layout.setSpacing(4)
        self.bar = QProgressBar()
        self.bar.setObjectName("deploymentProgressBar")
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        # The percentage belongs in the stage line; the bar stays a clean
        # visual indicator.
        self.bar.setTextVisible(False)
        self.bar.setFormat("%p%")
        self.bar.setFixedHeight(8)
        slot_layout.addWidget(self.bar)
        self.stage = QLabel("Ready to deploy")
        self.stage.setWordWrap(False)
        self.stage.setFixedHeight(24)
        self.stage.setStyleSheet("color: #a1a1aa;")
        slot_layout.addWidget(self.stage)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self.steps)
        layout.addWidget(slot)

    def begin(self) -> None:
        """Shows the bar at zero, in its neutral colour, for a new deploy."""
        self.activeChanged.emit(True)
        self.bar.setVisible(True)
        self.bar.setRange(0, 100)
        self.bar.setFormat("%p%")
        self.bar.setStyleSheet("")
        self.bar.setValue(0)
        self.stage.setVisible(True)
        self.stage.setStyleSheet("color: #a1a1aa;")
        self.stage.setText("Preparing...")
        self.failed = False
        self.steps.reset()
        self.steps.advance_to(0, "Preparing...")

    def busy(self, stage: str) -> None:
        """
        Puts the bar in its indeterminate state for work of unknown length.

        Args:
            stage: caption shown under the bar.

        Packaging cannot report a percentage -- the cost is dominated by files
        the packer has not looked at yet -- but it can report that it is
        running. A bar sweeping under a stage line is the difference between a
        tool that is working and a window that has stopped answering.
        """
        self.bar.setRange(0, 0)
        self.bar.setFormat("")
        self.stage.setText(stage)
        # Checking imports and the panel's packages is validation;
        # building the archive is packaging.
        self.steps.advance_to(1 if "Packag" in stage else 0, stage)

    def cancel(self, reason: str) -> None:
        """
        Stand the bar down without calling it a failure.

        Args:
            reason: caption shown under the bar.

        A deploy the operator called off is not a fault, and painting it red
        would teach them to ignore red.
        """
        self.activeChanged.emit(False)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFormat("%p%")
        self.bar.setStyleSheet("")
        self.stage.setStyleSheet("color: #a1a1aa;")
        self.stage.setText(reason)
        self.steps.reset(reason)

    def advance(self, percent: int, stage: str = "") -> None:
        """
        Moves the bar forward.

        Args:
            percent: absolute value, 0-100.
            stage: caption shown under the bar; blank leaves it unchanged.

        Never moves backwards, and never overwrites a failure: once a deploy
        has failed the bar must keep saying so until the next attempt.
        """
        if self.failed:
            return
        if self.bar.maximum() == 0:
            # Leaving the indeterminate state: a real percentage has arrived.
            self.bar.setRange(0, 100)
            self.bar.setValue(0)
        self.bar.setValue(max(self.bar.value(), int(percent)))
        if stage:
            self.stage.setText(stage)
        if percent >= PROGRESS_INSTALL_START:
            self.steps.advance_to(3, stage)
        elif percent >= PROGRESS_UPLOAD_START:
            self.steps.advance_to(2, stage)
        elif percent >= PROGRESS_PACKAGED:
            self.steps.set_state(0, "done")
            self.steps.set_state(1, "done", stage)

    def uploading(self, sent: int, total: int, elapsed_s: float) -> None:
        """Place the bar by the bytes of an upload that have been sent."""
        if not total:
            return
        self.advance(
            PROGRESS_UPLOAD_START
            + sent / total * (PROGRESS_UPLOAD_END - PROGRESS_UPLOAD_START),
            f"Uploading {sent / (1024 * 1024):.1f} / "
            f"{total / (1024 * 1024):.1f} MB "
            f"({sent / max(elapsed_s, 1e-6) / 1024:.0f} KB/s)",
        )

    def caption(self, text: str) -> None:
        """Change the stage line only."""
        self.stage.setText(text)

    def fail(self, reason: str) -> None:
        """
        Marks the deployment failed: red bar, the reason kept on screen.

        A failed deploy that merely stops leaves the operator reading a
        half-filled bar and guessing. The panel itself is safe either way --
        the installer rolls back on its own -- but the tool still has to say
        plainly that this attempt did not land.
        """
        self.activeChanged.emit(False)
        self.failed = True
        self.bar.setVisible(True)
        if self.bar.maximum() == 0:
            # A failure during an indeterminate stage: stop the sweep, and fill
            # the bar so the red says plainly that this attempt is over.
            self.bar.setRange(0, 100)
            self.bar.setValue(100)
        self.bar.setFormat("Failed")
        self.bar.setStyleSheet(
            "QProgressBar::chunk { background-color: #ef4444; }"
        )
        self.stage.setVisible(True)
        self.stage.setStyleSheet("color: #ef4444;")
        self.stage.setText(reason)
        self.steps.fail_current(reason)
        self.failedWith.emit(reason)

    def succeed(self) -> None:
        """Marks the deployment complete: full green bar."""
        self.activeChanged.emit(False)
        self.bar.setValue(100)
        self.bar.setFormat("Deployed")
        self.bar.setStyleSheet(
            "QProgressBar::chunk { background-color: #22c55e; }"
        )
        self.stage.setStyleSheet("color: #22c55e;")
        self.stage.setText("Running on the panel, and set as the boot default.")
        self.steps.finish("Running, and the boot default")
