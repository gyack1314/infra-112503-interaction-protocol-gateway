"""交互协议网关核心：能力协商、安全降级与最终决定的确认纪律。

老电视只能定期取消息（poll），新手机可以边收编辑反馈边继续操作（stream）。
网关把节目发布的能力契约接到不同版本的播放器上，全部规则确定、可重放：

- 握手：播放器报告它理解的交互版本、传输方式与确认能力，网关返回实际可用
  的能力组合，被降级的动作给出结构化理由；
- 契约：可按版本整体替换，也可撤销单项能力（retire）。替换不打断已有连接；
  被撤销的能力停止接纳新动作并要求重新协商；已被接受的操作仍按原约定完成；
- 切换：同一客户端更换连接方式时，多条预览可以合并，最终决定必须原样重送；
  连接缺少确认能力时保留未确认结果并告知等待兼容连接，不能用低版本的成功
  响应假装已经确认；
- 纪律：同一客户端的同一业务 id 只受理一次，防止两个仍活着的连接各自提交
  同一最终决定；观众之间看不到彼此的操作进度。
"""

from dataclasses import dataclass, field

TRANSPORTS = ("stream", "poll")

#: 各传输方式无法表达的特征：拖动视角的临时变化不能照搬成一串静态选项。
TRANSPORT_UNSUPPORTED = {"poll": frozenset({"continuous"})}

#: 表达并确认最终决定所需的设备能力。
CONFIRM_FEATURE = "confirm"

#: 操作的终态。
TERMINAL_STATES = frozenset({"confirmed", "settled", "abandoned"})


class GatewayError(Exception):
    """请求本身不合法：缺字段、类型错误或引用了不存在的对象。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _field(record, name):
    if name not in record:
        raise GatewayError("invalid_request", f"缺少字段 '{name}'")
    return record[name]


def _text(record, name):
    value = _field(record, name)
    if not isinstance(value, str) or not value:
        raise GatewayError("invalid_request", f"字段 '{name}' 应为非空字符串")
    return value


def _version(record):
    value = _field(record, "version")
    if type(value) is not int or value < 1:
        raise GatewayError("invalid_request", "字段 'version' 应为正整数")
    return value


def _features(record):
    value = _field(record, "features")
    if not isinstance(value, list) or any(not isinstance(f, str) or not f for f in value):
        raise GatewayError("invalid_request", "字段 'features' 应为字符串列表")
    if len(set(value)) != len(value):
        raise GatewayError("invalid_request", "字段 'features' 不应重复")
    return tuple(value)


@dataclass
class ContractAction:
    critical: bool
    needs: tuple


@dataclass
class ProfileVersion:
    profile: str
    version: int
    actions: dict
    retired: set = field(default_factory=set)


@dataclass
class Operation:
    id: str
    client: str
    profile: str
    action: str
    version: int
    critical: bool
    accepted_on: str
    state: str = "accepted"
    previews: list = field(default_factory=list)
    final_id: str = None
    final_value: object = None


@dataclass
class Connection:
    id: str
    client: str
    profile: str
    version: int
    transport: str
    features: tuple
    effective: frozenset
    dropped: tuple
    capabilities: dict
    alive: bool = True
    outbox: list = field(default_factory=list)
    deliveries: list = field(default_factory=list)
    delivered_finals: set = field(default_factory=set)


@dataclass
class ClientState:
    id: str
    connections: dict = field(default_factory=dict)
    operations: dict = field(default_factory=dict)
    latest_connection: str = None


def _capabilities(profile_version, effective):
    """按契约版本与连接的有效特征计算每个动作的可用性及降级理由。"""
    caps = {}
    for name, action in profile_version.actions.items():
        reasons = []
        for feature in action.needs:
            if feature not in effective:
                reasons.append({
                    "code": "missing_feature",
                    "feature": feature,
                    "detail": f"connection does not offer feature '{feature}'",
                })
        if action.critical and CONFIRM_FEATURE not in effective:
            if not any(r["code"] == "missing_feature" and r["feature"] == CONFIRM_FEATURE
                       for r in reasons):
                reasons.append({
                    "code": "critical_needs_confirm",
                    "detail": "critical action requires confirmation capability "
                              "on this connection",
                })
        caps[name] = {"enabled": not reasons, "critical": action.critical,
                      "reasons": reasons}
    return caps


class Gateway:
    """节目互动协议网关：所有规则确定、可重放。"""

    def __init__(self):
        self.profiles = {}
        self.clients = {}
        self.connections = {}
        self._inflight = {}

    # ---------------------------------------------------------------- 契约

    def publish_profile(self, record):
        """发布一个契约版本；已发布的版本不可改写，替换契约请发新版本。"""
        profile = _text(record, "profile")
        version = _version(record)
        actions = _field(record, "actions")
        if not isinstance(actions, dict) or not actions:
            raise GatewayError("invalid_request", "字段 'actions' 应为非空对象")
        parsed = {}
        for name, spec in actions.items():
            if not isinstance(name, str) or not name or not isinstance(spec, dict):
                raise GatewayError("invalid_request", "动作名应为非空字符串，规格应为对象")
            critical = spec.get("critical")
            if type(critical) is not bool:
                raise GatewayError("invalid_request",
                                   f"动作 '{name}' 需要布尔字段 'critical'")
            needs = spec.get("needs")
            if (not isinstance(needs, list)
                    or any(not isinstance(f, str) or not f for f in needs)):
                raise GatewayError("invalid_request",
                                   f"动作 '{name}' 的 'needs' 应为字符串列表")
            parsed[name] = ContractAction(critical=critical,
                                          needs=tuple(dict.fromkeys(needs)))
        versions = self.profiles.setdefault(profile, {})
        if version in versions:
            raise GatewayError("contract_version_exists",
                               f"契约 '{profile}' 的版本 {version} 已发布")
        versions[version] = ProfileVersion(profile=profile, version=version,
                                           actions=parsed)
        return {"ok": True, "profile": profile, "version": version,
                "actions": {name: {"critical": a.critical, "needs": list(a.needs)}
                            for name, a in parsed.items()}}

    def retire_action(self, record):
        """撤销某契约版本下某个动作的新受理资格；已接受的操作按原约定完成。"""
        profile = _text(record, "profile")
        version = _version(record)
        action = _text(record, "action")
        versions = self.profiles.get(profile)
        if versions is None:
            raise GatewayError("unknown_profile", f"未知契约 '{profile}'")
        profile_version = versions.get(version)
        if profile_version is None:
            raise GatewayError("unknown_version",
                               f"契约 '{profile}' 没有版本 {version}")
        if action not in profile_version.actions:
            raise GatewayError("unknown_action",
                               f"契约 '{profile}' 版本 {version} 没有动作 '{action}'")
        if action in profile_version.retired:
            return {"ok": True, "profile": profile, "version": version,
                    "action": action, "retired": True, "already_retired": True}
        profile_version.retired.add(action)
        in_flight = sum(
            1 for client in self.clients.values() for op in client.operations.values()
            if op.profile == profile and op.version == version
            and op.action == action and op.state not in TERMINAL_STATES)
        return {"ok": True, "profile": profile, "version": version,
                "action": action, "retired": True, "in_flight": in_flight,
                "detail": "new submissions stop here; accepted operations finish "
                          "under the original agreement"}

    # ---------------------------------------------------------------- 连接

    def _negotiate_version(self, profile, requested):
        versions = self.profiles.get(profile)
        if versions is None:
            raise GatewayError("unknown_profile", f"未知契约 '{profile}'")
        if requested in versions:
            return requested, None
        lower = [v for v in versions if v < requested]
        if not lower:
            raise GatewayError("no_compatible_version",
                               f"契约 '{profile}' 没有不高于 {requested} 的可用版本")
        negotiated = max(lower)
        return negotiated, (f"requested version {requested} is not published; "
                            f"negotiated {negotiated}")

    def _build_connection(self, client_state, profile, version, connection_id,
                          transport, features, requested_version, notes):
        if transport not in TRANSPORTS:
            raise GatewayError("invalid_request",
                               f"字段 'transport' 应为 {TRANSPORTS} 之一")
        if connection_id in self.connections:
            raise GatewayError("connection_exists", f"连接 '{connection_id}' 已存在")
        dropped = tuple(f for f in features
                        if f in TRANSPORT_UNSUPPORTED.get(transport, ()))
        effective = frozenset(features) - frozenset(dropped)
        profile_version = self.profiles[profile][version]
        caps = _capabilities(profile_version, effective)
        conn = Connection(id=connection_id, client=client_state.id, profile=profile,
                          version=version, transport=transport, features=features,
                          effective=effective, dropped=dropped, capabilities=caps)
        self.connections[connection_id] = conn
        client_state.connections[connection_id] = conn
        client_state.latest_connection = connection_id
        receipt = {
            "ok": True,
            "client": client_state.id,
            "connection": connection_id,
            "profile": profile,
            "transport": transport,
            "requested_version": requested_version,
            "version": version,
            "capabilities": caps,
            "degraded": sorted(n for n, c in caps.items() if not c["enabled"]),
            "dropped_features": [
                {"feature": f,
                 "detail": f"transport '{transport}' cannot express '{f}'"}
                for f in dropped],
            "notes": [n for n in notes if n],
        }
        return conn, receipt

    def open_connection(self, record):
        """握手：报告版本、传输方式与特性，返回实际可用的能力组合。"""
        profile = _text(record, "profile")
        client_id = _text(record, "client")
        connection_id = _text(record, "connection")
        requested = _version(record)
        transport = _text(record, "transport")
        features = _features(record)
        version, note = self._negotiate_version(profile, requested)
        client_state = self.clients.setdefault(client_id, ClientState(id=client_id))
        _, receipt = self._build_connection(
            client_state, profile, version, connection_id, transport, features,
            requested, [note] if note else [])
        return receipt

    def switch_transport(self, record):
        """同一客户端更换连接方式，按旧会话的协商结果与新特征恢复义务。"""
        client_id = _text(record, "client")
        connection_id = _text(record, "connection")
        transport = _text(record, "transport")
        features = _features(record)
        client_state = self.clients.get(client_id)
        if client_state is None or client_state.latest_connection is None:
            raise GatewayError("unknown_client", f"未知客户端 '{client_id}'")
        previous = client_state.connections[client_state.latest_connection]
        conn, receipt = self._build_connection(
            client_state, previous.profile, previous.version, connection_id,
            transport, features, previous.version, [])
        resumed = []
        for op in client_state.operations.values():
            if op.state in ("accepted", "preview"):
                if not op.previews:
                    resumed.append({"id": op.id, "action": op.action,
                                    "mode": "awaiting_update"})
                elif conn.transport == "stream":
                    for value in op.previews:
                        conn.deliveries.append({"type": "preview", "id": op.id,
                                                "action": op.action, "value": value})
                    resumed.append({"id": op.id, "action": op.action,
                                    "mode": "replayed_previews",
                                    "count": len(op.previews)})
                else:
                    conn.outbox.append({"type": "preview", "id": op.id,
                                        "action": op.action,
                                        "value": op.previews[-1]})
                    resumed.append({"id": op.id, "action": op.action,
                                    "mode": "merged_preview",
                                    "previews_merged": len(op.previews)})
            elif op.state == "final_pending":
                if CONFIRM_FEATURE in conn.effective:
                    message = {"type": "final", "id": op.id, "action": op.action,
                               "final_id": op.final_id, "value": op.final_value,
                               "critical": True}
                    if conn.transport == "stream":
                        conn.deliveries.append(message)
                    else:
                        conn.outbox.append(message)
                    conn.delivered_finals.add(op.final_id)
                    resumed.append({"id": op.id, "action": op.action,
                                    "mode": "redelivered_final",
                                    "final_id": op.final_id})
                else:
                    resumed.append({"id": op.id, "action": op.action,
                                    "mode": "awaiting_compatible_connection",
                                    "needs": [CONFIRM_FEATURE],
                                    "final_id": op.final_id,
                                    "detail": "final decision kept pending; not "
                                              "confirmable on this connection"})
        receipt["resumed"] = resumed
        return receipt

    # ---------------------------------------------------------------- 提交

    def submit_act(self, record):
        """受理一次动作提交；同一客户端的同一业务 id 只受理一次。"""
        connection_id = _text(record, "connection")
        business_id = _text(record, "id")
        action = _text(record, "action")
        conn = self.connections.get(connection_id)
        if conn is None:
            raise GatewayError("unknown_connection", f"未知连接 '{connection_id}'")
        client_state = self.clients[conn.client]
        profile_version = self.profiles[conn.profile][conn.version]
        if action not in profile_version.actions:
            newer = sorted(v for v, candidate in self.profiles[conn.profile].items()
                           if v > conn.version and action in candidate.actions)
            receipt = {"ok": False, "error": "unknown_action", "id": business_id,
                       "action": action, "connection": connection_id,
                       "renegotiation_required": bool(newer)}
            if newer:
                receipt["hint"] = (f"action appears in contract version {newer[0]}; "
                                   f"re-handshake to upgrade")
            return receipt
        if action in profile_version.retired:
            return {"ok": False, "error": "action_retired", "id": business_id,
                    "action": action, "connection": connection_id,
                    "renegotiation_required": True,
                    "detail": "capability was withdrawn; accepted operations "
                              "continue, new ones need renegotiation"}
        cap = conn.capabilities[action]
        if not cap["enabled"]:
            return {"ok": False, "error": "action_unavailable", "id": business_id,
                    "action": action, "connection": connection_id,
                    "reasons": cap["reasons"], "renegotiation_required": False}
        existing = client_state.operations.get(business_id)
        if existing is not None:
            return {"ok": False, "error": "duplicate_submission", "id": business_id,
                    "connection": connection_id,
                    "existing": {"state": existing.state, "action": existing.action,
                                 "accepted_on": existing.accepted_on}}
        spec = profile_version.actions[action]
        op = Operation(id=business_id, client=conn.client, profile=conn.profile,
                       action=action, version=conn.version, critical=spec.critical,
                       accepted_on=connection_id)
        client_state.operations[business_id] = op
        self._inflight.setdefault(business_id, []).append(conn.client)
        return {"ok": True, "id": business_id, "action": action,
                "client": conn.client, "connection": connection_id,
                "critical": spec.critical, "state": op.state}

    # ------------------------------------------------------------ 供应侧回执

    def apply_update(self, record):
        """供应侧报告某个已受理操作的 preview 或 final 结果。"""
        business_id = _text(record, "id")
        state = _text(record, "state")
        if state not in ("preview", "final"):
            raise GatewayError("invalid_request",
                               "字段 'state' 应为 'preview' 或 'final'")
        if state == "preview" and "final_id" in record:
            raise GatewayError("invalid_request", "preview 不应携带 'final_id'")
        value = record.get("value")
        candidates = self._inflight.get(business_id, [])
        if not candidates:
            closed = any(business_id in client.operations
                         for client in self.clients.values())
            return {"ok": False,
                    "error": "operation_closed" if closed else "unknown_operation",
                    "id": business_id}
        if len(candidates) > 1:
            return {"ok": False, "error": "ambiguous_operation", "id": business_id,
                    "detail": "multiple viewers have an open operation with this id"}
        client_state = self.clients[candidates[0]]
        op = client_state.operations[business_id]
        if state == "preview":
            return self._apply_preview(client_state, op, value)
        return self._apply_final(client_state, op, _text(record, "final_id"), value)

    def _apply_preview(self, client_state, op, value):
        if op.state not in ("accepted", "preview"):
            return {"ok": False, "error": "stale_preview", "id": op.id,
                    "state": op.state}
        op.previews.append(value)
        op.state = "preview"
        pushed, merged = [], []
        for conn in client_state.connections.values():
            message = {"type": "preview", "id": op.id, "action": op.action,
                       "value": value}
            if conn.transport == "stream":
                conn.deliveries.append(message)
                pushed.append(conn.id)
            else:
                # 轮询上同一操作只保留最新一条预览：多条预览合并送达。
                conn.outbox[:] = [m for m in conn.outbox
                                  if not (m.get("type") == "preview"
                                          and m.get("id") == op.id)]
                conn.outbox.append(message)
                merged.append(conn.id)
        return {"ok": True, "id": op.id, "state": "preview",
                "pushed": pushed, "merged": merged}

    def _apply_final(self, client_state, op, final_id, value):
        if op.state == "final_pending":
            if op.final_id == final_id:
                return {"ok": True, "id": op.id, "state": "final_pending",
                        "final_id": final_id,
                        "note": "final already registered; kept pending"}
            return {"ok": False, "error": "duplicate_final", "id": op.id,
                    "final_id": op.final_id}
        if op.state in TERMINAL_STATES:
            return {"ok": False, "error": "operation_closed", "id": op.id,
                    "state": op.state}
        op.final_id = final_id
        op.final_value = value
        message = {"type": "final", "id": op.id, "action": op.action,
                   "final_id": final_id, "value": value, "critical": op.critical}
        pushed, queued, withheld = [], [], []
        for conn in client_state.connections.values():
            if op.critical and CONFIRM_FEATURE not in conn.effective:
                withheld.append({"connection": conn.id,
                                 "detail": "connection cannot express final "
                                           "decisions without 'confirm'"})
                continue
            if conn.transport == "stream":
                conn.deliveries.append(dict(message))
                pushed.append(conn.id)
            else:
                conn.outbox.append(dict(message))
                queued.append(conn.id)
            if op.critical:
                conn.delivered_finals.add(final_id)
        if op.critical:
            op.state = "final_pending"
        else:
            op.state = "settled"
            self._close(op)
        receipt = {"ok": True, "id": op.id, "state": op.state,
                   "final_id": final_id, "confirmed": False,
                   "pushed": pushed, "queued": queued, "withheld": withheld}
        if op.critical:
            receipt["awaiting"] = ("client acknowledgement on a connection "
                                   "with 'confirm'")
        return receipt

    # ---------------------------------------------------------------- 确认

    def ack_final(self, record):
        """客户端确认曾交付的 final_id；无确认能力的连接不能假装确认。"""
        connection_id = _text(record, "connection")
        final_id = _text(record, "final_id")
        conn = self.connections.get(connection_id)
        if conn is None:
            raise GatewayError("unknown_connection", f"未知连接 '{connection_id}'")
        client_state = self.clients[conn.client]
        pending = self._find_final(client_state, final_id, "final_pending")
        if pending is None:
            done = self._find_final(client_state, final_id, "confirmed")
            if done is not None and CONFIRM_FEATURE in conn.effective:
                return {"ok": True, "final_id": final_id, "id": done.id,
                        "state": "confirmed", "idempotent": True}
            return {"ok": False, "error": "unknown_final", "final_id": final_id,
                    "connection": connection_id}
        if CONFIRM_FEATURE not in conn.effective:
            return {"ok": False, "error": "confirmation_not_expressible",
                    "final_id": final_id, "id": pending.id,
                    "connection": connection_id,
                    "state": "final_pending", "confirmed": False,
                    "awaiting": "a connection with 'confirm' capability",
                    "detail": "final decision is kept pending; a low-capability "
                              "success is not a confirmation"}
        if final_id not in conn.delivered_finals:
            return {"ok": False, "error": "final_not_delivered_here",
                    "final_id": final_id, "connection": connection_id}
        pending.state = "confirmed"
        self._close(pending)
        self._purge_final(client_state, final_id)
        return {"ok": True, "final_id": final_id, "id": pending.id,
                "state": "confirmed"}

    def abandon_final(self, record):
        """原客户端明确放弃一笔未确认的最终决定。"""
        connection_id = _text(record, "connection")
        final_id = _text(record, "final_id")
        conn = self.connections.get(connection_id)
        if conn is None:
            raise GatewayError("unknown_connection", f"未知连接 '{connection_id}'")
        client_state = self.clients[conn.client]
        pending = self._find_final(client_state, final_id, "final_pending")
        if pending is None:
            return {"ok": False, "error": "unknown_final", "final_id": final_id,
                    "connection": connection_id}
        pending.state = "abandoned"
        self._close(pending)
        self._purge_final(client_state, final_id)
        return {"ok": True, "final_id": final_id, "id": pending.id,
                "state": "abandoned",
                "detail": "client explicitly abandoned the pending final decision"}

    # ---------------------------------------------------------------- 查询

    def inspect(self, record):
        """查询某个客户端或某条连接；只报告与其自身操作有关的信息。"""
        client_id = record.get("client")
        connection_id = record.get("connection")
        if (client_id is None) == (connection_id is None):
            raise GatewayError("invalid_request",
                               "inspect 需要且只能需要 'client' 或 'connection' 之一")
        if connection_id is not None:
            conn = self.connections.get(connection_id)
            if conn is None:
                raise GatewayError("unknown_connection",
                                   f"未知连接 '{connection_id}'")
            client_state = self.clients[conn.client]
            connections = [conn]
        else:
            client_state = self.clients.get(client_id)
            if client_state is None:
                raise GatewayError("unknown_client", f"未知客户端 '{client_id}'")
            connections = list(client_state.connections.values())
        receipt = {"ok": True, "client": client_state.id,
                   "connections": [self._connection_view(c) for c in connections],
                   "operations": [self._operation_view(client_state, op)
                                  for op in client_state.operations.values()]}
        if connection_id is not None:
            receipt["connection"] = connection_id
        return receipt

    def poll(self, record):
        """轮询连接取走排队的消息；流式连接的消息已即时推送。"""
        connection_id = _text(record, "connection")
        conn = self.connections.get(connection_id)
        if conn is None:
            raise GatewayError("unknown_connection", f"未知连接 '{connection_id}'")
        messages = list(conn.outbox)
        conn.outbox.clear()
        conn.deliveries.extend(messages)
        receipt = {"ok": True, "connection": connection_id, "messages": messages}
        if conn.transport == "stream":
            receipt["note"] = ("stream connection receives pushes inline; "
                               "nothing is queued")
        return receipt

    # ---------------------------------------------------------------- 内部

    def _connection_view(self, conn):
        profile_version = self.profiles[conn.profile][conn.version]
        return {"connection": conn.id, "transport": conn.transport,
                "alive": conn.alive, "profile": conn.profile,
                "version": conn.version,
                "features": list(conn.features),
                "effective_features": sorted(conn.effective),
                "dropped_features": list(conn.dropped),
                "capabilities": conn.capabilities,
                "degraded": sorted(n for n, c in conn.capabilities.items()
                                   if not c["enabled"]),
                "retired": sorted(profile_version.retired),
                "outbox": list(conn.outbox),
                "deliveries": list(conn.deliveries),
                "delivered_finals": sorted(conn.delivered_finals)}

    def _operation_view(self, client_state, op):
        view = {"id": op.id, "action": op.action, "critical": op.critical,
                "state": op.state, "accepted_on": op.accepted_on,
                "previews": len(op.previews)}
        if op.final_id is not None:
            view["final_id"] = op.final_id
        view["continuation"] = self._continuation(client_state, op)
        return view

    @staticmethod
    def _continuation(client_state, op):
        if op.state == "accepted":
            return {"mode": "awaiting_supply",
                    "detail": "accepted; no feedback from the supply side yet"}
        if op.state == "preview":
            return {"mode": "preview_mergeable",
                    "detail": "previews are discardable; poll connections "
                              "receive only the latest"}
        if op.state == "final_pending":
            capable = [c.id for c in client_state.connections.values()
                       if CONFIRM_FEATURE in c.effective]
            if capable:
                return {"mode": "redeliver_final", "connections": capable,
                        "detail": "final decision can be re-sent as-is and "
                                  "confirmed"}
            return {"mode": "awaiting_capability", "needs": [CONFIRM_FEATURE],
                    "detail": "final decision kept pending; restore a connection "
                              "with 'confirm' to confirm it"}
        if op.state == "confirmed":
            return {"mode": "complete"}
        if op.state == "settled":
            return {"mode": "complete",
                    "detail": "non-critical final delivered informationally"}
        return {"mode": "abandoned"}

    @staticmethod
    def _find_final(client_state, final_id, state):
        for op in client_state.operations.values():
            if op.final_id == final_id and op.state == state:
                return op
        return None

    @staticmethod
    def _purge_final(client_state, final_id):
        for conn in client_state.connections.values():
            conn.outbox[:] = [m for m in conn.outbox
                              if not (m.get("type") == "final"
                                      and m.get("final_id") == final_id)]

    def _close(self, op):
        holders = self._inflight.get(op.id)
        if holders and op.client in holders:
            holders.remove(op.client)
            if not holders:
                del self._inflight[op.id]
