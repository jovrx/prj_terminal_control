import QtQuick
import QtQuick.Shapes

Shape {
    id: symbol
    required property string name
    required property color ink
    width: 20; height: 20
    preferredRendererType: Shape.CurveRenderer
    ShapePath {
        strokeWidth: 1.45
        strokeColor: symbol.ink
        fillColor: "transparent"
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        PathSvg {
            path: {
                switch (symbol.name) {
                case "terminal": return "M4 3.5 H16 Q18.5 3.5 18.5 6 V14 Q18.5 16.5 16 16.5 H4 Q1.5 16.5 1.5 14 V6 Q1.5 3.5 4 3.5 Z M5 7 L8 10 L5 13 M10.5 13 H14.5"
                case "pulse": return "M1.5 10 H5.5 L8 3 L12 17 L14.5 10 H18.5"
                case "retry": return "M17 8 A7.1 7.1 0 1 0 16.5 13 M17 3.5 V8 H12.5"
                case "folder": return "M1.5 7 V5.5 Q1.5 3.5 3.5 3.5 H7 L9 5.5 H16.5 Q18.5 5.5 18.5 7.5 V14.5 Q18.5 16.5 16.5 16.5 H3.5 Q1.5 16.5 1.5 14.5 Z M1.5 8.5 H18.5"
                case "power": return "M10 2 V9.5 M6 4.5 A7.2 7.2 0 1 0 14 4.5"
                default: return ""
                }
            }
        }
    }
}
