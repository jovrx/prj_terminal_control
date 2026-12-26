pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Templates as T

Item {
    id: root
    property var stateData: ({})
    signal action(string name)
    readonly property color ink: surfacePanel.ink
    readonly property color muted: surfacePanel.muted
    readonly property color accent: surfacePanel.accent
    readonly property color warning: root.stateData.dark ? "#f2c477" : "#935600"
    readonly property color hairline: surfacePanel.hairline
    readonly property color subtle: root.stateData.dark ? Qt.rgba(1, 1, 1, .055) : Qt.rgba(0.10, 0.12, 0.16, .045)
    readonly property bool notice: !!(root.stateData.attention || root.stateData.error)
    width: 352
    height: notice ? 320 : 268

    component Label: Text {
        color: root.ink
        font.family: "Microsoft YaHei UI"
        font.weight: Font.Medium
        font.pixelSize: 13
        verticalAlignment: Text.AlignVCenter
        textFormat: Text.PlainText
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
            radius: 10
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
            font.family: "Segoe UI"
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
        id: link
        required property string glyph
        width: 106
        height: 34
        contentItem: Row {
            spacing: 7
            Symbol { height: parent.height; text: link.glyph; color: root.muted; font.pixelSize: 14 }
            Label { height: parent.height; text: link.text; color: root.muted; font.pixelSize: 12 }
        }
        leftPadding: 9
    }

    TraySurface {
        id: surfacePanel
        dark: !!root.stateData.dark
        radius: 19

        Image {
            x: 22; y: 19; width: 132; height: 27
            fillMode: Image.PreserveAspectFit
            source: root.stateData.dark ? "../web/assets/termlooper-logo-white.svg"
                                   : "../web/assets/termlooper-logo.svg"
        }
        Row {
            anchors.right: parent.right; anchors.rightMargin: 21
            y: 19; height: 27; spacing: 7
            Rectangle {
                width: 6; height: 6; radius: 3
                anchors.verticalCenter: parent.verticalCenter
                color: root.stateData.dot || root.muted
            }
            Label {
                height: 27
                text: root.stateData.label || ""
                color: root.stateData.error ? surfacePanel.danger : root.muted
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
                Metric { count: root.stateData.terminals || "—"; caption: "终端" }
                Metric { count: root.stateData.running || "—"; caption: "执行中" }
                Metric { count: root.stateData.available || "—"; caption: "空闲可用" }
            }
            Rectangle { x: 96; y: 15; width: 1; height: 28; color: root.hairline }
            Rectangle { x: 192; y: 15; width: 1; height: 28; color: root.hairline }
        }

        Action {
            id: noticeButton
            objectName: "actionNotice"
            visible: root.notice
            x: 20; y: 144; width: 288; height: 40
            property color tone: root.stateData.error ? surfacePanel.danger : root.warning
            text: root.stateData.error ? (root.stateData.retry ? "服务未连接，点击重试" : "监控异常，查看详情")
                                   : (root.stateData.attention || 0) + " 项任务待处理"
            fill: Qt.alpha(tone, .105)
            onClicked: root.action(root.stateData.error ? (root.stateData.retry ? "retry" : "status") : "tasks")
            contentItem: Item {
                Symbol { x: 13; height: parent.height; text: root.stateData.error ? "\ue783" : "\ue7ba"; color: noticeButton.tone; font.pixelSize: 14 }
                Label { x: 37; height: parent.height; text: noticeButton.text; color: noticeButton.tone; font.pixelSize: 12 }
                Symbol { x: 261; height: parent.height; text: "\ue76c"; font.pixelSize: 11; color: noticeButton.tone }
            }
        }

        Action {
            id: openButton
            objectName: "actionOpen"
            x: 20; y: parent.height - 100; width: 288; height: 40
            text: "打开控制台"
            fill: root.stateData.dark ? Qt.rgba(0.39, 0.63, 0.96, .18) : Qt.rgba(0.12, 0.36, 0.82, .10)
            onClicked: root.action("open")
            contentItem: Item {
                Row {
                    anchors.centerIn: parent; spacing: 8
                    Label { height: 20; text: openButton.text; color: root.accent; font.pixelSize: 14 }
                    Symbol { height: 20; text: "\ue8a7"; color: root.accent; font.pixelSize: 13 }
                }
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
