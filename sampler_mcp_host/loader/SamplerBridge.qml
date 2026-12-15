import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Panels

PanelBase {
    id: root
    objectName: "SamplerMCPNextPanelRoot"
    property var bridge: null
    property int proxyAttempts: 0
    property string proxyError: ""
    // The Python loader deliberately registers after GUI readiness. Keep this
    // initial panel free of a module import that would fail before registration.
    // This is a fixed, product-owned QML component, never client-supplied code.
    Timer {
        interval: 500
        running: root.bridge === null && root.proxyAttempts < 180
        repeat: true
        triggeredOnStart: true
        onTriggered: {
            root.proxyAttempts += 1
            try {
                root.bridge = Qt.createQmlObject(
                    'import QtQuick; import SamplerMCPNext 1.0; SamplerBridgePanel {}',
                    root, "SamplerMCPNextPanelProxy")
                root.proxyError = ""
            } catch (error) {
                root.proxyError = String(error).slice(0, 500)
            }
        }
    }
    PanelContent {
        ColumnLayout {
            width: parent.width
            spacing: 12
            Label { text: "Substance Sampler MCP"; font.bold: true }
            Label {
                text: root.bridge ? root.bridge.connection :
                      (root.proxyAttempts < 180 ? "Waiting for GUI startup" : "Startup pending: inspect sampler-startup.log")
                wrapMode: Text.Wrap
                Layout.fillWidth: true
            }
            Label { text: root.bridge ? "Sampler " + root.bridge.version : "" }
            Switch {
                text: "Enable local bridge"
                enabled: root.bridge !== null
                checked: root.bridge ? root.bridge.bridgeEnabled : false
                onToggled: if (root.bridge) root.bridge.set_enabled(checked)
            }
            Label { text: root.bridge && root.bridge.job.length ? root.bridge.job : "No current job"; wrapMode: Text.Wrap; Layout.fillWidth: true }
            Label { text: root.bridge ? root.bridge.error : root.proxyError; visible: text.length > 0; wrapMode: Text.Wrap; Layout.fillWidth: true }
        }
    }
}
