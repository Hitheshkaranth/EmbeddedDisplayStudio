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
        id: btnAckAlarm
        x: 440
        y: 585
        width: 149
        height: 50
        text: "ACKNOWLEDGE ALL"
        cornerRadius: 12
        onClicked: Bus.write("ack.allalarms", true)
    }

    ShAlert {
        id: alertCaution2
        x: 25
        y: 554
        width: 316
        height: 112
        title: "CAUTION"
    }

    ShAlert {
        id: alertWarning
        x: 25
        y: 356
        width: 316
        height: 110
        title: "WARNING"
    }

    ShStatDot {
        id: alertStatus
        x: 490
        y: 390
        width: 45
        height: 45
    }

    Text {
        id: alertStatusCaption
        x: 490
        y: 442
        width: 99
        height: 24
        text: "Alert Status"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
    }

    ShButton {
        id: backFromAlerts
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
