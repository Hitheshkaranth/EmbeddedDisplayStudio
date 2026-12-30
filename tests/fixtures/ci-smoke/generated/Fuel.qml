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
        id: fuelFlow1
        x: 25
        y: 394
        width: 316
        height: 148
        label: "FUEL FLOW 1"
        value: 1250
    }

    ShDataField {
        id: fuelFlow2
        x: 684
        y: 394
        width: 315
        height: 148
        label: "FUEL FLOW 2"
        value: 1180
    }

    ShDataField {
        id: fuelPress
        x: 686
        y: 589
        width: 313
        height: 98
        label: "FUEL PRESS"
        value: 32
    }

    ShTrendChart {
        id: trendFuel
        x: 357
        y: 182
        width: 315
        height: 290
    }

    ShFuelQuantity {
        id: fuelQty
        x: 25
        y: 138
        width: 316
        height: 211
    }

    Text {
        id: fuelQtyCaption
        x: 25
        y: 356
        width: 316
        height: 19
        text: "Fuel Qty"
        font.pixelSize: 12
        font.bold: false
        color: "#a1a1aa"
        horizontalAlignment: Text.AlignLeft
        verticalAlignment: Text.AlignVCenter
    }

    ShButton {
        id: backFromFuel
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
