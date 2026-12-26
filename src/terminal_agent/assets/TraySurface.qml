pragma ComponentBehavior: Bound

import QtQuick

// Both tray popovers use the taskbar's light/dark mode, not the console preset.
Rectangle {
    id: surface
    required property bool dark
    readonly property color ink: dark ? "#f6f6f7" : "#1d1d1f"
    readonly property color muted: dark ? "#bbbbc1" : "#606066"
    readonly property color accent: dark ? "#97caff" : "#0060c9"
    readonly property color danger: dark ? "#ff9999" : "#b32333"
    readonly property color hairline: Qt.alpha(ink, .14)
    readonly property int inset: 11
    anchors.fill: parent
    anchors.margins: inset
    radius: 15
    gradient: Gradient {
        GradientStop { position: 0; color: surface.dark ? "#f5353538" : "#f9ffffff" }
        GradientStop { position: 1; color: surface.dark ? "#f529292b" : "#f6f3f3f5" }
    }
    border.color: dark ? "#40ffffff" : "#26000000"

    // Soft falloff inside the transparent window, also on the Qt software renderer.
    Repeater {
        model: 9
        Rectangle {
            required property int index
            z: -1
            x: -index; y: 2 - index
            width: surface.width + index * 2
            height: surface.height + index * 2
            radius: surface.radius + index
            color: Qt.rgba(0, 0, 0, (surface.dark ? .010 : .006) * (9 - index))
        }
    }
}
