pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Templates as T

Item {
    id: root
    property var menuItems: []
    property bool dark: true
    property color dot: "transparent"
    property bool error: false
    signal action(int command)
    readonly property int padding: 7
    readonly property int rowHeight: 38
    readonly property int dividerHeight: 12
    focus: true
    Keys.onDownPressed: Window.activeFocusItem.nextItemInFocusChain(true).forceActiveFocus(Qt.TabFocusReason)
    Keys.onUpPressed: Window.activeFocusItem.nextItemInFocusChain(false).forceActiveFocus(Qt.BacktabFocusReason)
    width: 304
    height: (surface.inset + padding) * 2 + menuItems.length * rowHeight + dividerHeight

    component Label: Text {
        font.family: "Microsoft YaHei UI"
        font.pixelSize: 14
        verticalAlignment: Text.AlignVCenter
        textFormat: Text.PlainText
        elide: Text.ElideRight
    }

    TraySurface {
        id: surface
        dark: root.dark
        Column {
            anchors.fill: parent
            anchors.margins: root.padding
            Repeater {
                model: root.menuItems
                delegate: Item {
                    id: entry
                    required property var modelData
                    width: parent.width
                    height: root.rowHeight + (modelData.divider ? root.dividerHeight : 0)

                    Rectangle {
                        visible: entry.modelData.divider
                        x: 10; y: root.dividerHeight / 2
                        width: parent.width - 20; height: 1
                        color: surface.hairline
                    }

                    T.AbstractButton {
                        id: row
                        readonly property bool selected: (hovered && activeFocus) || visualFocus || down
                        anchors.bottom: parent.bottom
                        width: parent.width; height: root.rowHeight
                        hoverEnabled: true
                        focusPolicy: Qt.StrongFocus
                        text: entry.modelData.label
                        Accessible.description: entry.modelData.detail
                        Keys.onReturnPressed: click()
                        onHoveredChanged: if (hovered) forceActiveFocus(Qt.MouseFocusReason)
                        onClicked: root.action(entry.modelData.command)
                        background: Rectangle {
                            radius: 8
                            color: row.down ? "#0055bd" : row.selected ? "#0969da" : "transparent"
                        }
                        contentItem: Item {
                            TrayGlyph {
                                id: glyph
                                x: 10; anchors.verticalCenter: parent.verticalCenter
                                name: entry.modelData.icon
                                ink: row.selected ? "white" : Qt.alpha(surface.ink, .88)
                            }
                            Label {
                                anchors.left: glyph.right; anchors.leftMargin: 10
                                anchors.right: hint.left; anchors.rightMargin: 8
                                height: parent.height
                                text: row.text
                                color: row.selected ? "white" : surface.ink
                            }
                            Row {
                                id: hint
                                anchors.right: parent.right; anchors.rightMargin: 12
                                height: parent.height
                                spacing: 6
                                Rectangle {
                                    visible: entry.modelData.status
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: 8; height: 8; radius: 4
                                    color: root.dot
                                    border.color: row.selected ? "#66ffffff" : surface.hairline
                                }
                                Label {
                                    height: parent.height
                                    text: entry.modelData.detail
                                    font.pixelSize: 12
                                    color: row.selected ? "white" : entry.modelData.status && root.error
                                           ? surface.danger : surface.muted
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
