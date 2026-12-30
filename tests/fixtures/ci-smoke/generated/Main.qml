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

    Text {
        id: screenTitle
        x: 24
        y: 36
        width: 607
        height: 39
        text: "Pump Station Overview"
        font.pixelSize: 27
        font.bold: true
        color: "#ecedee"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
        wrapMode: Text.NoWrap
    }

    Text {
        id: flowLampLabel
        x: 950
        y: 48
        width: 50
        height: 17
        text: "Flow OK"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
        wrapMode: Text.NoWrap
    }

    ShTelltale {
        id: flowLamp
        x: 909
        y: 40
        width: 32
        height: 32
        icon: "activity"
        lit: true
        color: "green"
    }

    Text {
        id: alarmLampLabel
        x: 846
        y: 48
        width: 48
        height: 17
        text: "Alarms"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
        wrapMode: Text.NoWrap
    }

    ShTelltale {
        id: alarmLamp
        x: 805
        y: 40
        width: 32
        height: 32
        icon: "alert-triangle"
        lit: true
    }

    Text {
        id: pumpRunningLampLabel
        x: 703
        y: 48
        width: 86
        height: 17
        text: "Pump Running"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
        wrapMode: Text.NoWrap
    }

    ShTelltale {
        id: pumpRunningLamp
        x: 663
        y: 40
        width: 32
        height: 32
        icon: "power"
        lit: true
        color: "green"
    }

    Rectangle {
        id: headerRule
        x: 24
        y: 95
        width: 976
        height: 1
        color: "#303036"
        border.width: 0
        radius: 0
    }

    ShCard {
        id: mainFlowRateCard
        x: 24
        y: 104
        width: 403
        height: 640
        color: "#18181b"
        border.color: "#303036"
        border.width: 1
        radius: 12

        Text {
            id: mainFlowRateHeading
            x: 16
            y: 17
            width: 371
            height: 22
            text: "Main Flow Rate"
            font.pixelSize: 15
            font.bold: true
            color: "#a1a1aa"
            horizontalAlignment: Text.AlignLeft
            verticalAlignment: Text.AlignVCenter
            wrapMode: Text.NoWrap
        }

        ShClusterGauge {
            id: mainFlowGauge
            x: 24
            y: 156
            width: 355
            height: 355
            minimumValue: 0
            maximumValue: 500
            majorStep: 100
            redlineFrom: 450
            readoutUnit: "m³/h"
            label: "Flow"
            value: Bus.value("ai.main_flow", 0)
        }
    }

    ShCard {
        id: pressuresTankLevelCard
        x: 443
        y: 104
        width: 196
        height: 640
        color: "#18181b"
        border.color: "#303036"
        border.width: 1
        radius: 12

        Text {
            id: pressuresTankLevelHeading
            x: 16
            y: 17
            width: 164
            height: 22
            text: "Pressures"
            font.pixelSize: 15
            font.bold: true
            color: "#a1a1aa"
            horizontalAlignment: Text.AlignLeft
            verticalAlignment: Text.AlignVCenter
            wrapMode: Text.NoWrap
        }

        ShGauge {
            id: suctionPressure
            x: 24
            y: 96
            width: 148
            height: 148
            label: "Suction"
            thresholdWarning: 2
            thresholdFault: 1
            minValue: 0
            maxValue: 16
            unit: "bar"
            value: Bus.value("ai.suction_p", 0)
        }

        ShGauge {
            id: dischargePressure
            x: 24
            y: 260
            width: 148
            height: 148
            label: "Discharge"
            minValue: 0
            maxValue: 16
            unit: "bar"
            thresholdWarning: 12.0
            thresholdFault: 14.0
            value: Bus.value("ai.discharge_p", 0)
        }

        ShAutoLevel {
            id: tankLevel
            x: 68
            y: 424
            width: 61
            height: 148
            minimumValue: 0
            maximumValue: 100
            topLabel: "Full"
            midLabel: "Normal"
            bottomLabel: "Low"
            redZoneSpan: 15
            icon: "droplet"
            curved: true
            value: Bus.value("ai.tank_level", 0)
        }
    }

    ShCard {
        id: motorCard
        x: 655
        y: 104
        width: 345
        height: 176
        color: "#18181b"
        border.color: "#303036"
        border.width: 1
        radius: 12

        Text {
            id: motorHeading
            x: 16
            y: 17
            width: 313
            height: 22
            text: "Motor"
            font.pixelSize: 15
            font.bold: true
            color: "#a1a1aa"
            horizontalAlignment: Text.AlignLeft
            verticalAlignment: Text.AlignVCenter
            wrapMode: Text.NoWrap
        }

        ShValueTile {
            id: motorCurrent
            x: 16
            y: 65
            width: 148
            height: 74
            label: "Current"
            unit: "A"
            state: (Bus.value("ai.motor_current", 0) > 55.0) ? "fault" : (Bus.value("ai.motor_current", 0) > 45.0) ? "warn" : "ok"
            value: Bus.value("ai.motor_current", 0)
        }

        ShValueTile {
            id: motorStatus
            x: 180
            y: 65
            width: 148
            height: 74
            label: "State"
            value: Bus.value("di.motor_running", 0)
        }
    }

    ShCard {
        id: controlsCard
        x: 655
        y: 296
        width: 345
        height: 104
        color: "#18181b"
        border.color: "#303036"
        border.width: 1
        radius: 12

        Text {
            id: controlsHeading
            x: 16
            y: 17
            width: 313
            height: 22
            text: "Controls"
            font.pixelSize: 15
            font.bold: true
            color: "#a1a1aa"
            horizontalAlignment: Text.AlignLeft
            verticalAlignment: Text.AlignVCenter
            wrapMode: Text.NoWrap
        }

        ShButton {
            id: startButton
            x: 16
            y: 44
            width: 148
            height: 44
            text: "Start"
            variant: "default"
            onClicked: Bus.write("do.pump_start", true)
        }

        ShButton {
            id: stopButton
            x: 180
            y: 44
            width: 148
            height: 44
            text: "Stop"
            variant: "destructive"
            onClicked: Bus.write("do.pump_stop", true)
        }
    }

    ShCard {
        id: alarmsCard
        x: 655
        y: 416
        width: 345
        height: 328
        color: "#18181b"
        border.color: "#303036"
        border.width: 1
        radius: 12

        ShAlarmTable {
            id: alarmTable
            x: 16
            y: 16
            width: 313
            height: 296
            maxVisible: 6
            title: "Active Alarms"
            showTimestamp: true
            rowHeight: 40
            alarms: Bus.activeAlarms
        }
    }
}
