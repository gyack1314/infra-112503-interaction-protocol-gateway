# 互动视频网关的连接能力协商与安全降级

连接可用 transport 为 stream 或 poll。契约列出动作类型与最低能力。连接号和客户端身份均为合成。

## 输入消息

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 at、消息名称 kind 与对象 record。at 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用写在 record 中。

- **profile**　公告 profile 的 version 与 actions。actions 映射动作的表达要求，critical 需精确确认，needs 列设备须支持的特征。
- **open**　client 报告 connection、version、transport 与 features。
- **act**　指定 connection 与客户端业务 id 提交动作。
- **update**　供应侧报告 id 的 preview 或 final 结果。
- **retire**　发布方撤销 profile/version 下某个 action 的新受理资格。
- **switch**　同一 client 更换连接方式，给出新的 connection 及 features。 网关按旧会话的有效协商结果和新特征决定哪些义务可以恢复。
- **ack**　客户端确认曾交付的 final_id。
- **inspect**　查询 client 或 connection。

## 示例

- cannot-confirm-after-fallback.jsonl
- withdraw-just-one-ability.jsonl

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

    python3 scenario_reader.py examples
    python3 -m unittest discover -v

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。

## 网关语义（确定规则）

`gateway.py` 是协议网关核心，把节目指令接口接到不同版本的播放器：

- **握手协商**：播放器报告交互版本、传输方式与特性，网关返回实际可用的能力组合；被降级的动作带结构化理由（缺特征、传输方式无法表达、关键动作缺确认能力）。轮询无法表达 `continuous` 一类连续变化，不能照搬成一串静态选项；关键动作隐式要求 `confirm` 能力，避免客户端悄悄提交本来不想确认的动作。
- **契约演进**：契约按版本发布，已发布版本不可改写；新版本不打断已有连接。`retire` 撤销单项能力的新受理资格并要求重新协商，已被接受的操作仍按原约定完成。只支持较低版本的终端仍按旧契约获得普通播放状态。
- **切换连接**：同一客户端可更换传输方式，旧连接保持存活。换成轮询时多条预览合并为最新一条；最终决定必须原样重送，或由客户端明确放弃（abandon）。连接缺少确认能力时保留未确认结果并告知等待兼容连接，绝不用低版本的成功响应假装已确认。
- **提交纪律**：同一客户端的同一业务 id 只受理一次，两条仍活着的连接不能各自提交同一最终决定。ack 只接受曾交付到该连接的 final_id，且该连接必须具备确认能力。
- **观众隔离**：inspect 与 ack 只涉及客户端自己的操作；同一节目另一观众的进度不可见，他人的 final_id 一律查无此项。

## 可运行接口

`server.py` 提供本地 HTTP 接口（仅本地模拟，后台不接真实播放器）：

    python3 server.py --port 8080

- POST `/profile` `/open` `/switch` `/act` `/update` `/retire` `/ack` `/abandon` —— 新增契约与终端、握手、切换协议、提交及确认，请求体即对应消息的 record。
- GET `/inspect?client=…` 或 `/inspect?connection=…` —— 运营查询：每个连接当前生效的合约与降级理由、每笔操作的低成本继续方式（合并预览、原样重送、等待恢复确认能力）。
- GET `/poll?connection=…` —— 轮询连接取走排队消息；GET `/healthz` 探活。

业务拒绝（如能力被撤销、重复提交）以 200 加 `{"ok": false, "error": …}` 回执返回；请求本身不合法（缺字段、未知连接）返回 400。

## 本地模拟客户端与回放

    python3 client_sim.py        # 模拟老电视与新手机演练三个场景并自检
    python3 run_scenario.py examples   # 回放演练记录，逐条打印网关回执
