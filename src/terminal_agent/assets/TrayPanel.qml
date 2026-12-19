import QtQuick
import QtQuick.Templates as T

Item {
    id: root
    required property url logo
    property var stateData: ({})
    signal action(string name)
    readonly property color ink: stateData.text || "#f5f5f7"
    readonly property color muted: stateData.muted || "#a7abb5"
    readonly property color surface: stateData.background || "#1c1d20"
    readonly property color accent: stateData.trayAccent || stateData.accent || "#8ab4f8"
    readonly property color warning: stateData.dark ? "#f2c477" : "#9a6100"
    readonly property color panel: stateData.dark ? Qt.rgba(0.10, 0.11, 0.13, .97) : Qt.rgba(0.99, 0.99, 1.0, .97)
    readonly property color panelTop: stateData.dark ? Qt.rgba(0.18, 0.19, 0.22, .94) : Qt.rgba(1.0, 1.0, 1.0, .95)
    // The tray surface is intentionally translucent, but not so much that text loses contrast.
    readonly property real panelOpacity: .92
    readonly property color hairline: stateData.dark ? Qt.rgba(1, 1, 1, .12) : Qt.rgba(0.12, 0.13, 0.16, .12)
    readonly property color subtle: stateData.dark ? Qt.rgba(1, 1, 1, .055) : Qt.rgba(0.10, 0.12, 0.16, .045)
    readonly property bool notice: !!(stateData.attention || stateData.error)
    width: 352
    height: notice ? 320 : 268

    component Label: Text {
        color: root.ink
        font.family: "Segoe UI Variable"
        font.weight: Font.Medium
        font.pixelSize: 13
        verticalAlignment: Text.AlignVCenter
        textFormat: Text.PlainText
        renderType: Text.NativeRendering
    }
    component Symbol: Label {
        font.family: "Segoe MDL2 Assets"
        font.pixelSize: 15
        renderType: Text.NativeRendering
    }
    component Action: T.AbstractButton {
        id: control
        property color fill: "transparent"
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Keys.onReturnPressed: click()
        HoverHandler { cursorShape: Qt.PointingHandCursor }
        background: Rectangle {
            color: control.down ? Qt.tint(control.fill, Qt.alpha(root.ink, .12))
                 : control.hovered ? Qt.tint(control.fill, Qt.alpha(root.ink, .07)) : control.fill
            radius: height / 2
            border.width: control.visualFocus ? 1 : 0
            border.color: root.accent
        }
    }
    component Metric: Item {
        required property string count
        required property string caption
        width: 96
        height: 58
        Label {
            anchors.horizontalCenter: parent.horizontalCenter
            y: 7
            text: parent.count
            font.family: "Segoe UI Variable"
            font.pixelSize: 23
            font.weight: Font.Medium
        }
        Label {
            anchors.horizontalCenter: parent.horizontalCenter
            y: 36
            text: parent.caption
            color: root.muted
            font.pixelSize: 11
        }
    }
    component Link: Action {
        required property string glyph
        width: 106
        height: 34
        contentItem: Row {
            spacing: 7
            Symbol { height: parent.height; text: glyph; color: root.muted; font.pixelSize: 14 }
            Label { height: parent.height; text: parent.parent.text; color: root.muted; font.pixelSize: 12 }
        }
        leftPadding: 9
    }

    // A restrained ambient shadow keeps the popover lifted without looking like a card.
    Repeater {
        model: 9
        Rectangle {
            required property int index
            anchors.fill: parent
            anchors.margins: 3 + index
            anchors.topMargin: 1 + index
            radius: 21 + index
            color: Qt.rgba(0, 0, 0, .006 * (10 - index))
        }
    }

    Rectangle {
        id: surfacePanel
        anchors.fill: parent
        anchors.margins: 11
        radius: 19
        gradient: Gradient {
            GradientStop { position: 0; color: Qt.alpha(root.panelTop, root.panelOpacity) }
            GradientStop { position: .14; color: Qt.alpha(root.panel, root.panelOpacity) }
            GradientStop { position: 1; color: Qt.alpha(root.panel, root.panelOpacity) }
        }
        border.color: root.hairline
        border.width: 1

        Row {
            x: 22; y: 19; spacing: 9
            Image { source: root.logo; width: 27; height: 27; mipmap: true }
            Label {
                text: "TermLooper"
                height: 27
                font.pixelSize: 16
                font.weight: Font.Medium
            }
        }
        Row {
            anchors.right: parent.right; anchors.rightMargin: 21
            y: 19; height: 27; spacing: 7
            Rectangle {
                width: 6; height: 6; radius: 3
                anchors.verticalCenter: parent.verticalCenter
                color: stateData.dot || root.muted
            }
            Label {
                height: 27
                text: stateData.label || ""
                color: stateData.error ? stateData.danger : stateData.online
                       ? (stateData.dark ? "#78d6a8" : "#2b7a54") : root.muted
                font.pixelSize: 12
            }
        }
        Rectangle {
            x: 21; y: 60; width: parent.width - 42; height: 1
            color: root.hairline
        }

        Rectangle {
            x: 20; y: 75; width: 288; height: 58
            radius: 13
            color: root.subtle
            border.color: Qt.alpha(root.ink, .045)
            border.width: 1
            Row {
                x: 0; y: 0; width: parent.width; height: parent.height
                Metric { count: stateData.terminals || "—"; caption: "终端" }
                Metric { count: stateData.running || "—"; caption: "执行中" }
                Metric { count: stateData.available || "—"; caption: "空闲可用" }
            }
            Rectangle { x: 96; y: 15; width: 1; height: 28; color: root.hairline }
            Rectangle { x: 192; y: 15; width: 1; height: 28; color: root.hairline }
        }

        Action {
            objectName: "actionNotice"
            visible: root.notice
            x: 20; y: 144; width: 288; height: 40
            property color tone: stateData.error ? stateData.danger : root.warning
            text: stateData.error ? (stateData.retry ? "服务未连接，点击重试" : "监控异常，查看详情")
                                   : (stateData.attention || 0) + " 项任务待处理"
            fill: Qt.alpha(tone, .105)
            onClicked: root.action(stateData.error ? (stateData.retry ? "retry" : "status") : "tasks")
            contentItem: Item {
                Symbol { x: 13; height: parent.height; text: stateData.error ? "\ue783" : "\ue7ba"; color: parent.parent.tone; font.pixelSize: 14 }
                Label { x: 37; height: parent.height; text: parent.parent.text; color: parent.parent.tone; font.pixelSize: 12 }
                Symbol { x: 261; height: parent.height; text: "\ue76c"; font.pixelSize: 11; color: parent.parent.tone }
            }
        }

        Action {
            id: openButton
            objectName: "actionOpen"
            x: 20; y: parent.height - 100; width: 288; height: 40
            text: "打开控制台"
            fill: root.stateData.dark ? Qt.rgba(0.39, 0.63, 0.96, .18) : Qt.rgba(0.12, 0.36, 0.82, .10)
            onClicked: root.action("open")
            contentItem: Row {
                anchors.centerIn: parent; spacing: 8
                Label {
                    height: 40; text: openButton.text; color: root.accent
                    font.pixelSize: 13; font.weight: Font.Medium
                }
                Symbol { height: 40; text: "\ue8a7"; color: root.accent; font.pixelSize: 13 }
            }
        }
        Link {
            objectName: "actionLogs"
            x: 11; y: parent.height - 50
            glyph: "\ue7b8"; text: "日志文件夹"
            onClicked: root.action("logs")
        }
        Link {
            objectName: "actionStatus"
            x: 224; y: parent.height - 50; width: 94
            glyph: "\ue946"; text: "服务详情"
            onClicked: root.action("status")
        }
    }
}
