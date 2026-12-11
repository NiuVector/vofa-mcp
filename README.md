# VOFA MCP

让 AI、VOFA+ 和采集脚本共享一个硬件串口。

VOFA MCP 提供本地串口桥接、7 个 MCP 工具和一个 VOFA+ QML 扩展面板。桥接进程统一打开串口，VOFA+ 通过 TCP 显示波形，AI 和脚本通过 MCP 或 HTTP 接口读取采样、加载命令和发送指令。

## 功能

- 同一份串口数据分发给多个 TCP 客户端。
- 完整命令排队发送，支持分包拼接和请求去重。
- 加载 VOFA+ 1.3 原生 .cmds.json 文件，扩展面板自动刷新。
- 解析 JustFloat 数据，按游标读取采样，录制 CSV。
- 断线时丢弃待发队列，重新连接由调用方显式发起。
- 服务仅监听本机回环地址。

## 安装和启动

需要 Python 3.10+。依赖为 pyserial。

    git clone https://github.com/NiuVector/vofa-mcp.git
    cd vofa-mcp
    python -m pip install -r requirements.txt
    python bridge.py serve --profile examples/motor.cmds.json

服务启动后保持串口关闭。在另一个终端连接实际设备。

    python bridge.py connect COM3 --baud 115200
    python bridge.py status

端口号和波特率按实际设备设置。串口已被其他程序占用时，服务会返回错误。

## 接入 VOFA+

先安装 SharedSerial 控件，参数填写本机 VOFA+ 可执行文件的实际路径。

    python bridge.py install-widget --vofa "C:\path\to\vofa+.exe"

重启 VOFA+，从控件列表添加一次 SharedSerial。在 VOFA+ 中选择 TCP 客户端，连接到 127.0.0.1:8765，接收协议选 JustFloat。波形 Δt 按固件发送周期设置。

SharedSerial 每秒读取一次当前命令文件，支持固定命令和带 %f 参数的数值输入。命令列表会跟随文件更新。

    python bridge.py profile examples/motor.cmds.json

加载配置只刷新命令面板。点击具体命令的发送按钮后，指令通过 VOFA+ 的 TCP 连接进入桥接队列。命令语义由设备固件定义，示例中的 m=0、s 和 filter 需与固件匹配。

## 接入 AI

用标准 MCP stdio 客户端启动 mcp_server.py。桥接服务需先运行，MCP 进程会从同目录的 runtime.json 读取本地接口地址和认证信息。

以 Codex 为例，填写两个可执行文件的绝对路径。

    codex mcp add vofa -- <Python绝对路径> <mcp_server.py绝对路径>
    codex mcp get vofa --json

其他 MCP 客户端使用相同的 command 和 args 配置。

| 工具 | 用途 |
|---|---|
| vofa_status | 查询连接状态、客户端数、最新采样和事件 |
| vofa_commands | 读取当前命令列表 |
| vofa_load_commands | 加载 .cmds.json 文件 |
| vofa_open_serial | 显式打开串口 |
| vofa_close_serial | 关闭串口并丢弃待发队列 |
| vofa_send_command | 按请求编号发送一条指令 |
| vofa_read_frames | 按游标读取 JustFloat 采样 |

MCP 进程启动时保持串口关闭。所有设备读写经过同一个桥接服务。

## 命令和采集

    python bridge.py send "filter=1!"
    python bridge.py send "s=150!" --id speed-set-001
    python bridge.py record capture.csv --seconds 10

命令支持最多 31 个可打印 ASCII 正文字符，以 ! 结束，可省略最后一个 !。TCP 输入也接受 CR 和 LF。

写队列默认间隔 100 ms，排队超过 2 秒的指令会被拒绝。API 使用相同 id 重试相同指令时会返回已有结果。去重记录存在于当前服务进程内。

written 表示指令已交给串口驱动。设备是否接受指令需通过固件应答或遥测确认。

CSV 包含帧序号、连接代次、主机接收时间和全部通道。一次录制要求连接代次和通道数量一致，历史帧过期时报告 dropped。

    python bridge.py disconnect
    python bridge.py stop-service

关闭通信时撤销待发队列。设备运行状态由固件管理，涉及运动设备时先确认所需的停机或保持状态。

## 本地 HTTP API

默认 TCP 数据端口为 8765，HTTP API 端口为 8766。可用 serve --tcp 和 --api 指定其他端口。QML 控件的 api 属性可设置为对应 HTTP 地址。

| 请求 | 参数和返回 |
|---|---|
| GET /status | 连接信息、计数、最新帧、最近事件 |
| GET /profile | 当前命令列表和 revision |
| GET /frames?after=N | 采样数组、next 游标、dropped 标志 |
| POST /profile | {"path":"命令文件绝对路径"} |
| POST /serial/open | {"port":"COM3","baud":115200} |
| POST /serial/close | {} |
| POST /send | {"command":"filter=1!","id":"request-001"} |
| POST /shutdown | {} |

POST 请求需带 X-Bridge-Key，密钥在运行时随机生成。runtime.json 包含此密钥，应保留在本机。写接口拒绝带浏览器 Origin 的请求。

TCP 数据端口面向本机可信客户端，收到的完整 ASCII 命令直接进入同一写队列。连接到它的客户端具有发送设备指令的能力。

Python 脚本可直接使用客户端函数。

    from bridge import client_api

    status = client_api("/status")
    result = client_api("/send", {"command": "filter=1!", "id": "display-001"})
    samples = client_api("/frames?after=0")

MCP 可用 VOFA_BRIDGE_STATE 环境变量指定其他 runtime.json 路径。

## 测试

    python -m unittest discover -v

测试覆盖多个客户端接收、分包和连续指令、去重、断线丢弃、慢客户端、配置刷新、MCP 初始化、参数校验及完整收发链路。串口使用模拟设备和 pyserial loop://，测试过程无需连接硬件。

已在 Windows、Python 3.12 环境运行测试。GitHub Actions 配置了 Windows/Linux 与 Python 3.10/3.12 的测试矩阵。

SharedSerial QML 在 Qt 6.8.3 测试宿主中完成过加载、HTTP 轮询和发送调用验证。目标 VOFA+ 1.3.10 宿主内的首次加载和具体设备的实板联调仍需验证。

## 当前范围

输入命令为 ASCII，采样解析为小端 JustFloat，最多 64 路有限浮点数。TCP 数据分发保留原始字节。SharedSerial 提供独立的扩展命令面板。

本项目是面向 VOFA+ 的独立集成工具。设备固件、波形显示配置和机械控制参数由使用者配置。

## 许可证

MIT，见 LICENSE。
