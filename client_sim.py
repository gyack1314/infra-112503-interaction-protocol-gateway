"""本地模拟客户端：用内存中的 HTTP 服务演练网关，后台不接真实播放器。

场景一：新手机的流式连接中途降级成老电视式轮询，未确认的最终决定被保留，
        不能用低版本的成功响应假装已确认，也不能被两条连接重复提交。
场景二：发布方撤销单项能力，新动作被要求重新协商，已接受的操作按原约定完成。
场景三：契约整体升级不打断已有连接，低版本终端仍能看普通播放状态；
        另一观众看不到这笔进度；客户端也可以明确放弃未确认的决定。

    python3 client_sim.py
"""

import json
import threading
import urllib.request

from server import make_server


class Sim:
    """本地模拟客户端：通过 HTTP 接口与网关交互。"""

    def __init__(self):
        self.server = make_server()
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        self.failures = []

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def post(self, path, payload):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        return self._open(request)

    def get(self, path):
        return self._open(urllib.request.Request(self.base + path))

    @staticmethod
    def _open(request):
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read())

    def check(self, condition, label, receipt):
        print(f"  {'✓' if condition else '✗'} {label}")
        if not condition:
            self.failures.append((label, receipt))


def scenario_stream_then_poll(sim):
    print("场景一：流式连接降级为轮询，未确认的最终决定不假装确认")
    r = sim.post("/profile", {"profile": "live", "version": 2, "actions": {
        "orbit": {"critical": False, "needs": ["continuous"]},
        "freeze": {"critical": True, "needs": ["confirm"]}}})
    sim.check(r["ok"], "发布契约 v2", r)
    r = sim.post("/open", {"profile": "live", "client": "phone",
                           "connection": "s1", "version": 2,
                           "transport": "stream",
                           "features": ["continuous", "confirm"]})
    sim.check(r["ok"] and not r["degraded"], "手机握手获得全部能力", r)
    r = sim.post("/act", {"connection": "s1", "id": "take", "action": "freeze"})
    sim.check(r["ok"], "提交关键动作 take", r)
    sim.post("/update", {"id": "take", "state": "preview", "value": "t"})
    r = sim.post("/update", {"id": "take", "state": "final",
                             "final_id": "f1", "value": "T"})
    sim.check(r["ok"] and r["pushed"] == ["s1"], "最终决定即时推送到流式连接", r)
    r = sim.post("/switch", {"client": "phone", "connection": "p1",
                             "transport": "poll", "features": []})
    sim.check(r["ok"] and r["degraded"] == ["freeze", "orbit"],
              "降级到轮询后 orbit/freeze 均不可用并给出理由", r)
    sim.check(r["resumed"][0]["mode"] == "awaiting_compatible_connection",
              "无确认能力的轮询：最终决定保留等待兼容连接", r)
    r = sim.post("/ack", {"connection": "p1", "final_id": "f1"})
    sim.check(not r["ok"] and r["error"] == "confirmation_not_expressible"
              and r["state"] == "final_pending",
              "无确认能力的连接不能确认，绝不假装成功", r)
    r = sim.post("/act", {"connection": "s1", "id": "take", "action": "freeze"})
    sim.check(not r["ok"] and r["error"] == "duplicate_submission",
              "两条仍活着的连接不能重复提交同一最终决定", r)
    r = sim.get("/inspect?client=phone")
    op = r["operations"][0]
    sim.check(op["state"] == "final_pending"
              and op["continuation"]["mode"] == "redeliver_final",
              "运营可见：take 仍待确认，可在有能力的连接上重送", r)
    r = sim.post("/switch", {"client": "phone", "connection": "p2",
                             "transport": "poll", "features": ["confirm"]})
    sim.check(r["resumed"][0]["mode"] == "redelivered_final",
              "有确认能力的新连接：最终决定原样重送", r)
    messages = sim.get("/poll?connection=p2")["messages"]
    sim.check(any(m.get("final_id") == "f1" for m in messages),
              "轮询取回被重送的决定", messages)
    r = sim.post("/ack", {"connection": "p2", "final_id": "f1"})
    sim.check(r["ok"] and r["state"] == "confirmed", "最终决定完成确认", r)


def scenario_retire(sim):
    print("场景二：撤销单项能力，已接受的操作按原约定完成")
    sim.post("/profile", {"profile": "news", "version": 1, "actions": {
        "filter": {"critical": True, "needs": ["confirm"]},
        "read": {"critical": False, "needs": []}}})
    sim.post("/open", {"profile": "news", "client": "tv", "connection": "t1",
                       "version": 1, "transport": "poll",
                       "features": ["confirm"]})
    r = sim.post("/act", {"connection": "t1", "id": "old", "action": "filter"})
    sim.check(r["ok"], "受理老电视提交的 filter", r)
    r = sim.post("/retire", {"profile": "news", "version": 1,
                             "action": "filter"})
    sim.check(r["ok"] and r["in_flight"] == 1, "撤销 filter，在途操作不受影响", r)
    r = sim.post("/act", {"connection": "t1", "id": "new", "action": "filter"})
    sim.check(not r["ok"] and r["error"] == "action_retired"
              and r["renegotiation_required"],
              "撤销后的新动作被拒绝并要求重新协商", r)
    r = sim.post("/act", {"connection": "t1", "id": "state", "action": "read"})
    sim.check(r["ok"], "普通播放状态动作继续可用", r)
    r = sim.post("/update", {"id": "old", "state": "final",
                             "final_id": "f2", "value": "settled"})
    sim.check(r["ok"] and r["queued"] == ["t1"],
              "已接受操作按原约定出最终决定", r)
    r = sim.post("/ack", {"connection": "t1", "final_id": "f2"})
    sim.check(r["ok"] and r["state"] == "confirmed", "原约定下完成确认", r)


def scenario_upgrade_and_isolation(sim):
    print("场景三：契约升级不打断播放，观众之间互不可见，可明确放弃")
    sim.post("/profile", {"profile": "show", "version": 1, "actions": {
        "react": {"critical": True, "needs": ["confirm"]},
        "watch": {"critical": False, "needs": []}}})
    sim.post("/open", {"profile": "show", "client": "oldtv", "connection": "o1",
                       "version": 1, "transport": "poll",
                       "features": ["confirm"]})
    sim.post("/act", {"connection": "o1", "id": "r1", "action": "react"})
    sim.post("/profile", {"profile": "show", "version": 2, "actions": {
        "react2": {"critical": True, "needs": ["confirm"]},
        "watch": {"critical": False, "needs": []}}})
    r = sim.post("/act", {"connection": "o1", "id": "w1", "action": "watch"})
    sim.check(r["ok"], "契约升级后旧连接仍能看普通播放状态", r)
    r = sim.post("/act", {"connection": "o1", "id": "r2", "action": "react2"})
    sim.check(not r["ok"] and r.get("renegotiation_required"),
              "旧连接遇到新版本动作被要求重新协商", r)
    r = sim.post("/update", {"id": "r1", "state": "final",
                             "final_id": "f9", "value": "hot"})
    sim.check(r["ok"] and r["state"] == "final_pending",
              "升级期间已接受操作继续出最终决定", r)
    sim.post("/open", {"profile": "show", "client": "fan", "connection": "f1",
                       "version": 2, "transport": "stream",
                       "features": ["confirm"]})
    r = sim.post("/ack", {"connection": "f1", "final_id": "f9"})
    sim.check(not r["ok"] and r["error"] == "unknown_final",
              "另一观众不能确认别人的最终决定", r)
    r = sim.get("/inspect?client=fan")
    sim.check(all(op["id"] != "r1" for op in r["operations"]),
              "同一节目另一观众的进度不被共享", r)
    r = sim.post("/abandon", {"connection": "o1", "final_id": "f9"})
    sim.check(r["ok"] and r["state"] == "abandoned",
              "原客户端明确放弃未确认的决定", r)
    r = sim.get("/inspect?client=oldtv")
    modes = {op["id"]: op["continuation"]["mode"] for op in r["operations"]}
    sim.check(modes.get("r1") == "abandoned", "运营可见 r1 已被放弃", r)


def main():
    with Sim() as sim:
        scenario_stream_then_poll(sim)
        scenario_retire(sim)
        scenario_upgrade_and_isolation(sim)
    if sim.failures:
        print(f"\n{len(sim.failures)} 项检查未通过：")
        for label, receipt in sim.failures:
            print(f"  ✗ {label}: {json.dumps(receipt, ensure_ascii=False)}")
        raise SystemExit(1)
    print("\n全部检查通过")


if __name__ == "__main__":
    main()
