// Generated from .edsui; edit the source model, not this file.
import QtQuick 2.15

Rectangle {
    id: app
    width: 1024
    height: 768
    color: "#101418"
    // Page id -> generated file; navigate actions name the id.
    readonly property var pages: ({"main": "Main.qml", "fuel": "Fuel.qml", "details": "Details.qml", "trends": "Trends.qml", "health": "Health.qml", "engine2": "Engine2.qml", "alerts": "Alerts.qml", "engine1": "Engine1.qml"})
    property string currentPage: "main"
    function navigate(pageId) {
        if (pages[pageId] !== undefined) currentPage = pageId
    }
    Loader {
        id: pageLoader
        anchors.fill: parent
        source: app.pages[app.currentPage]
        onLoaded: item.navigateRequested.connect(app.navigate)
    }
}
