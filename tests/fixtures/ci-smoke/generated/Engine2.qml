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

    ShButton {
        id: btnSelectEngine2
        x: 440
        y: 585
        width: 149
        height: 45
        text: "ENGINE 2"
        cornerRadius: 12
        onClicked: Bus.write("do.engine_sel", 2)
    }

    ShStatDot {
        id: eng2status2
        x: 160
        y: 585
        width: 45
        height: 45
    }

    Text {
        id: eng2statusCaption
        x: 160
        y: 637
        width: 84
        height: 24
        text: "Eng2Status"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
    }

    ShButton {
        id: backFromEngine2
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
