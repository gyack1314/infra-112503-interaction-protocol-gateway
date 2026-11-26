"""把演练记录逐条交给网关，打印每条输入得到的回执。

    python3 run_scenario.py examples
    python3 run_scenario.py examples/cannot-confirm-after-fallback.jsonl

每个 JSONL 文件是一段独立输入记录，回放时使用全新的网关。业务拒绝
（ok 为 false）是协议的正常输出；只有请求本身不合法才视为故障。
"""

import argparse
import json
from pathlib import Path

from gateway import Gateway, GatewayError
from scenario_reader import iter_messages

KINDS = {
    "profile": "publish_profile",
    "open": "open_connection",
    "act": "submit_act",
    "update": "apply_update",
    "retire": "retire_action",
    "switch": "switch_transport",
    "ack": "ack_final",
    "abandon": "abandon_final",
    "inspect": "inspect",
}


def replay(path, gateway=None):
    """逐条执行记录，返回 (消息, 回执, 是否故障) 三元组列表。"""
    gateway = gateway if gateway is not None else Gateway()
    registry = path.parent / "message_types.json"
    supported = set(json.loads(registry.read_text(encoding="utf-8")))
    steps = []
    for message in iter_messages(path, supported):
        handler = getattr(gateway, KINDS[message["kind"]])
        try:
            steps.append((message, handler(message["record"]), False))
        except GatewayError as error:
            receipt = {"ok": False, "error": error.code, "detail": error.message}
            steps.append((message, receipt, True))
    return steps


def main():
    parser = argparse.ArgumentParser(description="回放节目演练记录并打印网关回执")
    parser.add_argument("path", type=Path, help="单个 JSONL 文件或包含 JSONL 的目录")
    args = parser.parse_args()
    paths = sorted(args.path.glob("*.jsonl")) if args.path.is_dir() else [args.path]
    if not paths:
        raise SystemExit("没有可读取的场景")
    faulty = False
    for path in paths:
        print(f"== {path.name} ==")
        for message, receipt, fault in replay(path):
            line = json.dumps(receipt, ensure_ascii=False, sort_keys=True)
            print(f"at={message['at']} {message['kind']} -> {line}")
            faulty = faulty or fault
        print()
    raise SystemExit(1 if faulty else 0)


if __name__ == "__main__":
    main()
