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

    ShDataField {
        id: endurance
        x: 25
        y: 338
        width: 316
        height: 148
        label: "ENDURANCE"
        value: 2
    }

    Text {
        id: clock2
        x: 25
        y: 25
        width: 974
        height: 41
        text: "19 FEB 2025 14:22:07 ZULU"
        font.pixelSize: 19
        color: "#8a97a8"
    }

    ShDataField {
        id: thr1
        x: 357
        y: 338
        width: 314
        height: 148
        label: "THRUST 1"
        value: 92
    }

    ShDataField {
        id: thr2
        x: 684
        y: 338
        width: 315
        height: 148
        label: "THRUST 2"
        value: 88
    }

    ShButton {
        id: btnAckSelected
        x: 440
        y: 585
        width: 149
        height: 50
        text: "ACK SELECTED"
        cornerRadius: 12
        onClicked: Bus.write("ack.selectedalarm", true)
    }

    ShButton {
        id: backFromDetails
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
