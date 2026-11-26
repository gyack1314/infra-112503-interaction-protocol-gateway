"""网关的本地 HTTP 接口。

新增契约与终端、执行握手、切换协议、提交及确认都通过这个可运行接口完成；
运营可查询每个连接当前生效的合约、各动作的低成本继续方式，以及哪一步仍
需恢复设备能力。后台不接真实播放器，仅供本地模拟。

    python3 server.py --port 8080

POST /profile /open /switch /act /update /retire /ack /abandon
GET  /inspect?client=… 或 /inspect?connection=…、/poll?connection=…、/healthz
"""

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from gateway import Gateway, GatewayError

POST_ROUTES = {
    "/profile": "publish_profile",
    "/open": "open_connection",
    "/switch": "switch_transport",
    "/act": "submit_act",
    "/update": "apply_update",
    "/retire": "retire_action",
    "/ack": "ack_final",
    "/abandon": "abandon_final",
}


class GatewayHandler(BaseHTTPRequestHandler):
    gateway = None
    lock = None

    def _call(self, method, record):
        with self.lock:
            try:
                return 200, getattr(self.gateway, method)(record)
            except GatewayError as error:
                return 400, {"ok": False, "error": error.code,
                             "detail": error.message}

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        method = POST_ROUTES.get(urlparse(self.path).path)
        if method is None:
            return self._send(404, {"ok": False, "error": "unknown_path"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"ok": False, "error": "invalid_json"})
        if not isinstance(body, dict):
            return self._send(400, {"ok": False, "error": "invalid_request",
                                    "detail": "请求体应为对象"})
        status, receipt = self._call(method, body)
        self._send(status, receipt)

    def do_GET(self):
        parsed = urlparse(self.path)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        if parsed.path == "/healthz":
            return self._send(200, {"ok": True})
        if parsed.path == "/inspect":
            return self._send(*self._call("inspect", query))
        if parsed.path == "/poll":
            return self._send(*self._call("poll", query))
        self._send(404, {"ok": False, "error": "unknown_path"})

    def log_message(self, *args):
        pass


def make_server(host="127.0.0.1", port=0, gateway=None):
    handler = type("BoundGatewayHandler", (GatewayHandler,), {})
    handler.gateway = gateway if gateway is not None else Gateway()
    handler.lock = threading.Lock()
    return ThreadingHTTPServer((host, port), handler)


def main():
    parser = argparse.ArgumentParser(description="交互协议网关的本地接口")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    server = make_server(args.host, args.port)
    print(f"网关接口监听在 http://{args.host}:{args.port}（仅本地模拟，不接真实播放器）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
