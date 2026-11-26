"""网关核心规则的单元测试：协商、降级、切换、确认纪律与观众隔离。"""

import unittest
from pathlib import Path

from gateway import ClientState, Gateway, GatewayError, Operation
from run_scenario import replay

ACTIONS = {
    "orbit": {"critical": False, "needs": ["continuous"]},
    "freeze": {"critical": True, "needs": ["confirm"]},
    "read": {"critical": False, "needs": []},
}


def make_gateway():
    gateway = Gateway()
    gateway.publish_profile({"profile": "p", "version": 2, "actions": ACTIONS})
    return gateway


def open_stream(gateway, client="c", connection="s1"):
    return gateway.open_connection({
        "profile": "p", "client": client, "connection": connection,
        "version": 2, "transport": "stream",
        "features": ["continuous", "confirm"]})


class HandshakeTests(unittest.TestCase):
    def test_stream_client_gets_full_capabilities(self):
        receipt = open_stream(make_gateway())
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["degraded"], [])
        self.assertTrue(all(c["enabled"]
                            for c in receipt["capabilities"].values()))

    def test_poll_tv_degrades_with_structured_reasons(self):
        receipt = make_gateway().open_connection({
            "profile": "p", "client": "c", "connection": "t1",
            "version": 2, "transport": "poll", "features": []})
        self.assertEqual(receipt["degraded"], ["freeze", "orbit"])
        orbit_codes = {r["code"]
                       for r in receipt["capabilities"]["orbit"]["reasons"]}
        self.assertEqual(orbit_codes, {"missing_feature"})
        freeze_codes = {r["code"]
                        for r in receipt["capabilities"]["freeze"]["reasons"]}
        self.assertIn("missing_feature", freeze_codes)

    def test_poll_transport_drops_claimed_continuous(self):
        receipt = make_gateway().open_connection({
            "profile": "p", "client": "c", "connection": "t1",
            "version": 2, "transport": "poll",
            "features": ["continuous", "confirm"]})
        self.assertEqual([d["feature"] for d in receipt["dropped_features"]],
                         ["continuous"])
        self.assertIn("orbit", receipt["degraded"])
        self.assertNotIn("freeze", receipt["degraded"])

    def test_critical_action_implicitly_requires_confirm(self):
        gateway = Gateway()
        gateway.publish_profile({"profile": "p", "version": 1, "actions": {
            "vote": {"critical": True, "needs": []}}})
        receipt = gateway.open_connection({
            "profile": "p", "client": "c", "connection": "t1",
            "version": 1, "transport": "poll", "features": []})
        codes = {r["code"] for r in receipt["capabilities"]["vote"]["reasons"]}
        self.assertIn("critical_needs_confirm", codes)

    def test_requested_version_beyond_latest_negotiates_down(self):
        receipt = make_gateway().open_connection({
            "profile": "p", "client": "c", "connection": "n1",
            "version": 9, "transport": "stream",
            "features": ["continuous", "confirm"]})
        self.assertEqual(receipt["version"], 2)
        self.assertTrue(receipt["notes"])

    def test_lower_version_client_still_served(self):
        gateway = make_gateway()
        gateway.publish_profile({"profile": "p", "version": 1, "actions": {
            "read": {"critical": False, "needs": []}}})
        receipt = gateway.open_connection({
            "profile": "p", "client": "c", "connection": "t1",
            "version": 1, "transport": "poll", "features": []})
        self.assertEqual(receipt["version"], 1)
        self.assertTrue(receipt["capabilities"]["read"]["enabled"])

    def test_unknown_profile_and_incompatible_version_rejected(self):
        gateway = make_gateway()
        with self.assertRaises(GatewayError):
            gateway.open_connection({
                "profile": "nope", "client": "c", "connection": "x",
                "version": 1, "transport": "poll", "features": []})
        with self.assertRaises(GatewayError):
            gateway.open_connection({
                "profile": "p", "client": "c", "connection": "y",
                "version": 1, "transport": "poll", "features": []})

    def test_duplicate_connection_id_rejected(self):
        gateway = make_gateway()
        open_stream(gateway)
        with self.assertRaises(GatewayError):
            open_stream(gateway)

    def test_republish_same_version_rejected(self):
        gateway = make_gateway()
        with self.assertRaises(GatewayError):
            gateway.publish_profile({"profile": "p", "version": 2,
                                     "actions": ACTIONS})


class ActTests(unittest.TestCase):
    def test_act_on_degraded_action_rejected(self):
        gateway = make_gateway()
        gateway.open_connection({
            "profile": "p", "client": "c", "connection": "t1",
            "version": 2, "transport": "poll", "features": []})
        receipt = gateway.submit_act({"connection": "t1", "id": "a1",
                                      "action": "freeze"})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"], "action_unavailable")
        self.assertTrue(receipt["reasons"])

    def test_duplicate_submission_across_live_connections(self):
        gateway = make_gateway()
        open_stream(gateway)
        gateway.submit_act({"connection": "s1", "id": "take",
                            "action": "freeze"})
        gateway.switch_transport({"client": "c", "connection": "p1",
                                  "transport": "poll", "features": []})
        receipt = gateway.submit_act({"connection": "s1", "id": "take",
                                      "action": "freeze"})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"], "duplicate_submission")
        self.assertEqual(receipt["existing"]["accepted_on"], "s1")

    def test_same_id_for_different_viewers_is_fine(self):
        gateway = make_gateway()
        open_stream(gateway, client="甲", connection="s1")
        open_stream(gateway, client="乙", connection="s2")
        self.assertTrue(gateway.submit_act(
            {"connection": "s1", "id": "take", "action": "read"})["ok"])
        self.assertTrue(gateway.submit_act(
            {"connection": "s2", "id": "take", "action": "read"})["ok"])

    def test_unknown_connection_raises(self):
        with self.assertRaises(GatewayError):
            make_gateway().submit_act({"connection": "ghost", "id": "a",
                                       "action": "read"})


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.gateway = make_gateway()
        open_stream(self.gateway)
        self.gateway.open_connection({
            "profile": "p", "client": "c", "connection": "t1",
            "version": 2, "transport": "poll", "features": ["confirm"]})

    def test_previews_push_on_stream_and_merge_on_poll(self):
        self.gateway.submit_act({"connection": "t1", "id": "r",
                                 "action": "read"})
        self.gateway.apply_update({"id": "r", "state": "preview", "value": 1})
        self.gateway.apply_update({"id": "r", "state": "preview", "value": 2})
        view = self.gateway.inspect({"client": "c"})
        connections = {c["connection"]: c for c in view["connections"]}
        previews = [m for m in connections["t1"]["outbox"]
                    if m["type"] == "preview"]
        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0]["value"], 2)
        pushed = [m["value"] for m in connections["s1"]["deliveries"]
                  if m["type"] == "preview"]
        self.assertEqual(pushed, [1, 2])

    def test_poll_drains_outbox_once(self):
        self.gateway.submit_act({"connection": "t1", "id": "r",
                                 "action": "read"})
        self.gateway.apply_update({"id": "r", "state": "preview", "value": 1})
        first = self.gateway.poll({"connection": "t1"})
        self.assertEqual(len(first["messages"]), 1)
        second = self.gateway.poll({"connection": "t1"})
        self.assertEqual(second["messages"], [])

    def test_stream_poll_has_nothing_queued(self):
        receipt = self.gateway.poll({"connection": "s1"})
        self.assertEqual(receipt["messages"], [])
        self.assertIn("note", receipt)

    def test_non_critical_final_settles_without_ack(self):
        self.gateway.submit_act({"connection": "t1", "id": "r",
                                 "action": "read"})
        receipt = self.gateway.apply_update(
            {"id": "r", "state": "final", "final_id": "f0", "value": "v"})
        self.assertEqual(receipt["state"], "settled")
        ack = self.gateway.ack_final({"connection": "t1", "final_id": "f0"})
        self.assertFalse(ack["ok"])

    def test_stale_preview_and_duplicate_final_rejected(self):
        self.gateway.submit_act({"connection": "s1", "id": "take",
                                 "action": "freeze"})
        self.gateway.apply_update({"id": "take", "state": "final",
                                   "final_id": "f1", "value": "T"})
        stale = self.gateway.apply_update({"id": "take", "state": "preview",
                                           "value": "late"})
        self.assertEqual(stale["error"], "stale_preview")
        other = self.gateway.apply_update({"id": "take", "state": "final",
                                           "final_id": "f2", "value": "T2"})
        self.assertEqual(other["error"], "duplicate_final")
        same = self.gateway.apply_update({"id": "take", "state": "final",
                                          "final_id": "f1", "value": "T"})
        self.assertTrue(same["ok"])

    def test_unknown_and_closed_operation_update(self):
        missing = self.gateway.apply_update({"id": "ghost",
                                             "state": "preview", "value": 1})
        self.assertEqual(missing["error"], "unknown_operation")


class SwitchAndConfirmTests(unittest.TestCase):
    def setUp(self):
        self.gateway = make_gateway()
        open_stream(self.gateway)
        self.gateway.submit_act({"connection": "s1", "id": "take",
                                 "action": "freeze"})
        self.gateway.apply_update({"id": "take", "state": "preview",
                                   "value": "t"})
        self.gateway.apply_update({"id": "take", "state": "final",
                                   "final_id": "f1", "value": "T"})

    def test_final_withheld_without_confirm_and_ack_not_faked(self):
        receipt = self.gateway.switch_transport(
            {"client": "c", "connection": "p1", "transport": "poll",
             "features": []})
        self.assertEqual(receipt["resumed"][0]["mode"],
                         "awaiting_compatible_connection")
        ack = self.gateway.ack_final({"connection": "p1", "final_id": "f1"})
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["error"], "confirmation_not_expressible")
        view = self.gateway.inspect({"client": "c"})
        self.assertEqual(view["operations"][0]["state"], "final_pending")

    def test_switch_to_capable_connection_redelivers_final_as_is(self):
        self.gateway.switch_transport({"client": "c", "connection": "p1",
                                       "transport": "poll", "features": []})
        receipt = self.gateway.switch_transport(
            {"client": "c", "connection": "p2", "transport": "poll",
             "features": ["confirm"]})
        resumed = receipt["resumed"][0]
        self.assertEqual(resumed["mode"], "redelivered_final")
        self.assertEqual(resumed["final_id"], "f1")
        queued = self.gateway.poll({"connection": "p2"})["messages"]
        self.assertEqual([m["final_id"] for m in queued
                          if m["type"] == "final"], ["f1"])
        ack = self.gateway.ack_final({"connection": "p2", "final_id": "f1"})
        self.assertTrue(ack["ok"])
        self.assertEqual(ack["state"], "confirmed")

    def test_ack_on_original_stream_connection_works(self):
        ack = self.gateway.ack_final({"connection": "s1", "final_id": "f1"})
        self.assertTrue(ack["ok"])
        again = self.gateway.ack_final({"connection": "s1", "final_id": "f1"})
        self.assertTrue(again["ok"])
        self.assertTrue(again["idempotent"])

    def test_ack_requires_delivery_to_that_connection(self):
        self.gateway.open_connection({
            "profile": "p", "client": "c", "connection": "s9",
            "version": 2, "transport": "stream",
            "features": ["continuous", "confirm"]})
        # s9 有确认能力，但 f1 从未交付给它（它在最终决定之后才被打开，
        # 且没有走 switch 恢复义务）。
        receipt = self.gateway.ack_final({"connection": "s9",
                                          "final_id": "f1"})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"], "final_not_delivered_here")

    def test_abandon_releases_pending_final(self):
        self.gateway.switch_transport({"client": "c", "connection": "p1",
                                       "transport": "poll", "features": []})
        receipt = self.gateway.abandon_final({"connection": "p1",
                                              "final_id": "f1"})
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["state"], "abandoned")
        late = self.gateway.ack_final({"connection": "s1", "final_id": "f1"})
        self.assertFalse(late["ok"])

    def test_switch_merges_previews_for_poll(self):
        gateway = make_gateway()
        open_stream(gateway)
        gateway.submit_act({"connection": "s1", "id": "r", "action": "read"})
        gateway.apply_update({"id": "r", "state": "preview", "value": 1})
        gateway.apply_update({"id": "r", "state": "preview", "value": 2})
        receipt = gateway.switch_transport(
            {"client": "c", "connection": "p1", "transport": "poll",
             "features": []})
        resumed = {r["id"]: r for r in receipt["resumed"]}
        self.assertEqual(resumed["r"]["mode"], "merged_preview")
        self.assertEqual(resumed["r"]["previews_merged"], 2)
        messages = gateway.poll({"connection": "p1"})["messages"]
        self.assertEqual([m["value"] for m in messages], [2])


class ContractChangeTests(unittest.TestCase):
    def test_retire_blocks_new_actions_but_inflight_completes(self):
        gateway = Gateway()
        gateway.publish_profile({"profile": "p", "version": 1, "actions": {
            "filter": {"critical": True, "needs": ["confirm"]},
            "read": {"critical": False, "needs": []}}})
        gateway.open_connection({"profile": "p", "client": "c",
                                 "connection": "x", "version": 1,
                                 "transport": "poll", "features": ["confirm"]})
        gateway.submit_act({"connection": "x", "id": "old",
                            "action": "filter"})
        retired = gateway.retire_action({"profile": "p", "version": 1,
                                         "action": "filter"})
        self.assertEqual(retired["in_flight"], 1)
        blocked = gateway.submit_act({"connection": "x", "id": "new",
                                      "action": "filter"})
        self.assertEqual(blocked["error"], "action_retired")
        self.assertTrue(blocked["renegotiation_required"])
        still = gateway.submit_act({"connection": "x", "id": "state",
                                    "action": "read"})
        self.assertTrue(still["ok"])
        update = gateway.apply_update({"id": "old", "state": "final",
                                       "final_id": "f2", "value": "settled"})
        self.assertTrue(update["ok"])
        ack = gateway.ack_final({"connection": "x", "final_id": "f2"})
        self.assertEqual(ack["state"], "confirmed")

    def test_retire_is_idempotent(self):
        gateway = make_gateway()
        first = gateway.retire_action({"profile": "p", "version": 2,
                                       "action": "read"})
        second = gateway.retire_action({"profile": "p", "version": 2,
                                        "action": "read"})
        self.assertTrue(first["ok"])
        self.assertTrue(second["already_retired"])

    def test_new_version_does_not_interrupt_existing_connections(self):
        gateway = Gateway()
        gateway.publish_profile({"profile": "p", "version": 1, "actions": {
            "read": {"critical": False, "needs": []}}})
        gateway.open_connection({"profile": "p", "client": "c",
                                 "connection": "x", "version": 1,
                                 "transport": "poll", "features": []})
        gateway.publish_profile({"profile": "p", "version": 2, "actions": {
            "read": {"critical": False, "needs": []},
            "vote": {"critical": True, "needs": ["confirm"]}}})
        self.assertTrue(gateway.submit_act(
            {"connection": "x", "id": "r1", "action": "read"})["ok"])
        vote = gateway.submit_act({"connection": "x", "id": "v1",
                                   "action": "vote"})
        self.assertEqual(vote["error"], "unknown_action")
        self.assertTrue(vote["renegotiation_required"])
        upgraded = gateway.open_connection({
            "profile": "p", "client": "c", "connection": "y", "version": 2,
            "transport": "stream", "features": ["confirm"]})
        self.assertEqual(upgraded["version"], 2)
        self.assertTrue(upgraded["capabilities"]["vote"]["enabled"])


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.gateway = make_gateway()
        open_stream(self.gateway, client="甲", connection="s1")
        open_stream(self.gateway, client="乙", connection="s2")

    def test_ack_other_viewers_final_is_unknown(self):
        self.gateway.submit_act({"connection": "s1", "id": "take",
                                 "action": "freeze"})
        self.gateway.apply_update({"id": "take", "state": "final",
                                   "final_id": "f1", "value": "T"})
        receipt = self.gateway.ack_final({"connection": "s2",
                                          "final_id": "f1"})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"], "unknown_final")

    def test_inspect_scoped_to_own_operations(self):
        self.gateway.submit_act({"connection": "s1", "id": "mine",
                                 "action": "read"})
        self.gateway.submit_act({"connection": "s2", "id": "theirs",
                                 "action": "read"})
        view = self.gateway.inspect({"client": "乙"})
        self.assertEqual([op["id"] for op in view["operations"]], ["theirs"])
        by_connection = self.gateway.inspect({"connection": "s2"})
        self.assertEqual([c["connection"] for c in by_connection["connections"]],
                         ["s2"])
        self.assertEqual([op["id"] for op in by_connection["operations"]],
                         ["theirs"])

    def test_ambiguous_update_rejected(self):
        self.gateway.submit_act({"connection": "s1", "id": "same",
                                 "action": "read"})
        self.gateway.submit_act({"connection": "s2", "id": "same",
                                 "action": "read"})
        receipt = self.gateway.apply_update({"id": "same",
                                             "state": "preview", "value": 1})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error"], "ambiguous_operation")


class InspectTests(unittest.TestCase):
    def test_continuation_redeliver_final_lists_capable_connections(self):
        gateway = make_gateway()
        open_stream(gateway)
        gateway.submit_act({"connection": "s1", "id": "take",
                            "action": "freeze"})
        gateway.apply_update({"id": "take", "state": "final",
                              "final_id": "f1", "value": "T"})
        gateway.switch_transport({"client": "c", "connection": "p1",
                                  "transport": "poll", "features": []})
        view = gateway.inspect({"client": "c"})
        continuation = view["operations"][0]["continuation"]
        self.assertEqual(continuation["mode"], "redeliver_final")
        self.assertEqual(continuation["connections"], ["s1"])
        connection = {c["connection"]: c
                      for c in view["connections"]}["p1"]
        self.assertEqual(connection["degraded"], ["freeze", "orbit"])
        reasons = connection["capabilities"]["freeze"]["reasons"]
        self.assertEqual(reasons[0]["feature"], "confirm")

    def test_continuation_awaiting_capability_without_capable_connection(self):
        client = ClientState(id="c")
        op = Operation(id="take", client="c", profile="p", action="freeze",
                       version=2, critical=True, accepted_on="s1",
                       state="final_pending")
        continuation = Gateway._continuation(client, op)
        self.assertEqual(continuation["mode"], "awaiting_capability")
        self.assertEqual(continuation["needs"], ["confirm"])

    def test_inspect_requires_exactly_one_selector(self):
        gateway = make_gateway()
        with self.assertRaises(GatewayError):
            gateway.inspect({})
        with self.assertRaises(GatewayError):
            gateway.inspect({"client": "c", "connection": "s1"})


class ExampleReplayTests(unittest.TestCase):
    folder = Path(__file__).with_name("examples")

    def replay(self, name):
        steps = replay(self.folder / name)
        self.assertFalse(any(fault for _, _, fault in steps))
        return {message["at"]: receipt for message, receipt, _ in steps}

    def test_cannot_confirm_after_fallback(self):
        by_at = self.replay("cannot-confirm-after-fallback.jsonl")
        self.assertEqual(by_at[5]["resumed"][0]["mode"],
                         "awaiting_compatible_connection")
        self.assertEqual(by_at[6]["error"], "confirmation_not_expressible")
        self.assertFalse(by_at[6]["ok"])
        self.assertEqual(by_at[7]["error"], "duplicate_submission")
        inspect = by_at[8]
        self.assertEqual(inspect["operations"][0]["state"], "final_pending")
        self.assertEqual(by_at[9]["resumed"][0]["mode"], "redelivered_final")
        self.assertTrue(by_at[10]["ok"])
        self.assertEqual(by_at[10]["state"], "confirmed")

    def test_withdraw_just_one_ability(self):
        by_at = self.replay("withdraw-just-one-ability.jsonl")
        self.assertEqual(by_at[3]["in_flight"], 1)
        self.assertEqual(by_at[4]["error"], "action_retired")
        self.assertTrue(by_at[4]["renegotiation_required"])
        self.assertTrue(by_at[5]["ok"])
        self.assertEqual(by_at[6]["queued"], ["x"])
        self.assertTrue(by_at[7]["ok"])
        inspect = by_at[8]
        states = {op["id"]: op["state"] for op in inspect["operations"]}
        self.assertEqual(states["old"], "confirmed")
        self.assertEqual(states["state"], "accepted")


if __name__ == "__main__":
    unittest.main()
