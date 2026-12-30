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

    ShTrendChart {
        id: trendEGT
        x: 25
        y: 81
        width: 646
        height: 438
    }

    ShDataField {
        id: egt1
        x: 684
        y: 254
        width: 315
        height: 148
        label: "EGT 1"
        value: 720
    }

    ShDataField {
        id: oilp1
        x: 751
        y: 25
        width: 180
        height: 41
        label: "OIL P 1"
        value: 42
    }

    ShDataField {
        id: oilT1
        x: 684
        y: 81
        width: 315
        height: 148
        label: "OIL T 1"
        value: 180
    }

    ShDataField {
        id: vib1
        x: 25
        y: 534
        width: 316
        height: 148
        label: "VIB 1"
        value: 0.4
    }

    ShDataField {
        id: egt2
        x: 684
        y: 420
        width: 315
        height: 99
        label: "EGT 2"
        value: 710
    }

    ShTelltale {
        id: nozzle2
        x: 565
        y: 575
        width: 60
        height: 60
        label: "NOZZLE 2"
    }

    ShDataField {
        id: oilp2
        x: 257
        y: 25
        width: 180
        height: 41
        label: "OIL P 2"
        value: 44
    }

    ShDataField {
        id: oilT2
        x: 684
        y: 534
        width: 315
        height: 148
        label: "OIL T 2"
        value: 175
    }

    ShDataField {
        id: vib2
        x: 357
        y: 575
        width: 150
        height: 70
        label: "VIB 2"
        value: 0.3
    }

    ShButton {
        id: backFromHealth
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
