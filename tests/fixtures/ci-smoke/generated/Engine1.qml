// Generated from .edsui; edit the source model, not this file.
import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import Shadcn 1.0

Rectangle {
    id: root
    width: 1024
    height: 768
    color: "#101418"
    signal navigateRequested(string pageId)

    ShStatDot {
        id: eng1status2
        x: 160
        y: 587
        width: 45
        height: 45
    }

    Text {
        id: eng1statusCaption
        x: 160
        y: 639
        width: 45
        height: 19
        text: "Eng1Status"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
    }

    ShButton {
        id: backFromEngine1
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
