import QtQuick
import QtQuick.Templates as T

Item {
    id: root
    property var menuItems: []
    property var palette: ({})
    property int menuHeight: 80
    signal action(int command)
    readonly property color surface: palette.background || "#1c1d20"
    readonly property color text: palette.text || "#f5f5f7"
    readonly property color muted: palette.muted || "#a7abb5"
    readonly property color accent: palette.accent || "#8ab4f8"
    readonly property color hover: palette.hover || "#2a2d34"
    readonly property color danger: palette.danger || "#ff9b9b"
    // Keep the popup readable while allowing the desktop to show through.
    readonly property real surfaceOpacity: 0.92
    width: 304
    height: menuHeight

    component TextLabel: Text {
        font.family: "Segoe UI Variable"
        font.weight: Font.Medium
        color: root.text
        verticalAlignment: Text.AlignVCenter
        textFormat: Text.PlainText
        renderType: Text.NativeRendering
    }
    component Symbol: TextLabel {
        font.family: "Segoe MDL2 Assets"
        font.pixelSize: 15
    }

    Repeater {
        model: 8
        Rectangle {
            required property int index
            anchors.fill: parent
            anchors.margins: 2 + index
            anchors.topMargin: index
            radius: 17 + index
            color: Qt.rgba(0, 0, 0, .006 * (9 - index))
        }
    }

    Rectangle {
        anchors.fill: parent
        anchors.margins: 8
        radius: 16
        color: Qt.alpha(root.surface, root.surfaceOpacity)
        border.color: Qt.alpha(root.text, .12)
        border.width: 1

        Column {
            anchors.fill: parent
            anchors.margins: 8
            spacing: 0
            Repeater {
                model: root.menuItems
                delegate: Item {
                    required property var modelData
                    width: parent.width
                    height: modelData.separator ? 13 : 42

                    Rectangle {
                        visible: modelData.separator
                        x: 8; y: 6; width: parent.width - 16; height: 1
                        color: Qt.alpha(root.text, .12)
                    }

                    T.AbstractButton {
                        id: row
                        visible: !modelData.separator
                        anchors.fill: parent
                        hoverEnabled: true
                        focusPolicy: Qt.StrongFocus
                        Keys.onReturnPressed: click()
                        HoverHandler { cursorShape: Qt.PointingHandCursor }
                        background: Rectangle {
                            radius: 10
                            color: row.down ? Qt.tint(root.hover, Qt.alpha(root.text, .10))
                                 : row.hovered ? root.hover : "transparent"
                        }
                        onClicked: root.action(modelData.command)
                        contentItem: Item {
                            Symbol {
                                x: 10; width: 23; height: parent.height
                                text: modelData.glyph
                                color: row.hovered ? root.accent : root.muted
                                horizontalAlignment: Text.AlignHCenter
                            }
                            TextLabel {
                                x: 43; y: 0; width: parent.width - 145; height: parent.height
                                text: modelData.label
                                font.pixelSize: 13
                            }
                            TextLabel {
                                x: parent.width - 97; y: 0; width: 88; height: parent.height
                                text: modelData.detail
                                color: modelData.command === 1002 && modelData.detail === "服务异常" ? root.danger : root.muted
                                font.pixelSize: 11
                                horizontalAlignment: Text.AlignRight
                            }
                        }
                    }
                }
            }
        }
    }
}
