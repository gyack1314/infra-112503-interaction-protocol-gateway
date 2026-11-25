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
