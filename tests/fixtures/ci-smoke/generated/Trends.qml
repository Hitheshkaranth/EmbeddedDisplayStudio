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
        id: trendRPM
        x: 274
        y: 81
        width: 479
        height: 438
    }

    ShButton {
        id: backFromTrends
        x: 452
        y: 701
        width: 120
        height: 40
        text: "‹ Main"
        onClicked: root.navigateRequested("main")
    }
}
