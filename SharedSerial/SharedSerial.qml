import QtQuick 2.12
import QtQuick.Controls 2.12
import QtQuick.Layouts 1.12
import MyModules 1.0

ResizableRectangle {
    id: root
    property string path: "SharedSerial"
    property string api: "http://127.0.0.1:8766"
    property string revision: ""
    property string profileName: "等待本地服务"
    property var commands: []
    property var bridgeState: ({connected: false, tcp_clients: 0})
    property string notice: ""
    property bool profileBusy: false
    property bool statusBusy: false
    width: 480
    height: 560
    minimumWidth: 360
    minimumHeight: 220
    full_parent_enabled: true
    color: appTheme.bgColor
    border.width: 1
    border.color: appTheme.lineColor
    radius: 6

    function getJson(endpoint, callback) {
        var xhr = new XMLHttpRequest()
        xhr.open("GET", root.api + endpoint)
        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE) return
            try {
                if (xhr.status !== 200) throw new Error("HTTP " + xhr.status)
                callback(JSON.parse(xhr.responseText), "")
            } catch (e) {
                callback(null, String(e))
            }
        }
        xhr.send()
    }

    function refreshProfile() {
        if (profileBusy) return
        profileBusy = true
        getJson("/profile", function(value, err) {
            profileBusy = false
            if (err) { notice = "命令加载失败：" + err; return }
            if (value.revision !== revision) {
                revision = value.revision
                profileName = value.name || "尚未加载命令"
                commands = value.commands || []
                notice = "命令已更新，共 " + commands.length + " 条"
            }
        })
    }

    function refreshStatus() {
        if (statusBusy) return
        statusBusy = true
        getJson("/status", function(value, err) {
            statusBusy = false
            if (err) {
                bridgeState = {connected: false, tcp_clients: 0}
                return
            }
            bridgeState = value
        })
    }

    function sendCommand(command, parameter) {
        if (!sys_manager.connected || !bridgeState.connected || bridgeState.tcp_clients < 1) {
            notice = "先将 VOFA+ 的 TCP 客户端连至 127.0.0.1:8765"
            return
        }
        if (command.template) {
            var value = Number(parameter)
            if (String(parameter).trim() === "" || !isFinite(value)) {
                notice = "请输入有效数字"
                return
            }
            command = command.command.replace("%f", String(value))
        } else {
            command = command.command
        }
        // The native TCP interface forwards through the single serial owner.
        sys_manager.send_string(command)
        notice = "已提交 " + command + "，板端执行结果请看遥测通道"
    }

    Timer { interval: 1000; running: true; repeat: true; triggeredOnStart: true; onTriggered: root.refreshProfile() }
    Timer { interval: 500; running: true; repeat: true; triggeredOnStart: true; onTriggered: root.refreshStatus() }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8
        Label {
            text: root.profileName
            font.pixelSize: 18
            font.bold: true
            color: appTheme.fontColor
            Layout.fillWidth: true
            elide: Text.ElideRight
        }
        Label {
            text: root.bridgeState.connected
                ? "串口 " + root.bridgeState.port + " · TCP 客户端 " + root.bridgeState.tcp_clients
                : "串口未连接 · 可先加载命令"
            color: root.bridgeState.connected ? appTheme.goodColor : appTheme.fontColor
            Layout.fillWidth: true
        }
        Label {
            text: "命令文件自动刷新 · 点击单条发送"
            color: appTheme.fontColor
            opacity: 0.65
        }
        ListView {
            id: commandList
            clip: true
            Layout.fillWidth: true
            Layout.fillHeight: true
            model: root.commands
            spacing: 7
            ScrollBar.vertical: ScrollBar {}
            delegate: Rectangle {
                width: commandList.width - 12
                height: 81
                radius: 4
                color: appTheme.objColor
                border.width: 1
                border.color: appTheme.lineColor
                Column {
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: 7
                    spacing: 4
                    Label {
                        text: modelData.group
                        color: appTheme.fontColor
                        opacity: 0.65
                        font.pixelSize: 10
                        width: parent.width
                        elide: Text.ElideLeft
                    }
                    RowLayout {
                        width: parent.width
                        Label {
                            text: modelData.name
                            Layout.fillWidth: true
                            color: appTheme.fontColor
                            elide: Text.ElideRight
                        }
                        TextField {
                            id: parameter
                            visible: modelData.template
                            placeholderText: "数值"
                            Layout.preferredWidth: 90
                            selectByMouse: true
                        }
                        Button {
                            text: "发送"
                            enabled: sys_manager.connected && root.bridgeState.connected
                            onClicked: root.sendCommand(modelData, parameter.text)
                        }
                    }
                }
            }
        }
        Label {
            text: root.notice
            color: appTheme.fontColor
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            font.pixelSize: 11
        }
    }

    MyMenu {
        id: menu
        DeleteMenuItem { target: root }
    }
    Connections {
        target: root.mouse
        onClicked: { if (mouse.button === Qt.RightButton) menu.popup() }
    }
    function get_widget_ctx() {
        return {path: path, ctx: {".": {ctx: get_ctx(), api: api}}}
    }
    function set_widget_ctx(value) {
        __set_ctx__(root, value.ctx)
    }
}
