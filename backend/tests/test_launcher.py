import unittest
from contextlib import nullcontext
from unittest.mock import patch, Mock

import launcher


class StartupTest(unittest.TestCase):
    def run_request(self, request, state, lock=True):
        messages = []
        with (patch.object(launcher, "snapshot", side_effect=[state.copy(), {"app": "ready", "bge": "ready"}]),
              patch.object(launcher, "start_lock", return_value=nullcontext(lock)),
              patch.object(launcher, "probe", return_value="ready"),
              patch.object(launcher, "spawn", return_value=Mock()) as spawn):
            launcher.handle(request, lambda m: messages.append({**m, "state": m.get("state", {}).copy()}))
        return messages, [call.args[0] for call in spawn.call_args_list]

    def test_cold_and_repeated_start(self):
        events, commands = self.run_request({"action": "start"}, {"app": "off", "bge": "off"})
        self.assertEqual(commands, ["bge", "app"])
        self.assertEqual([e["state"]["bge"] for e in events], ["starting", "ready", "ready"])
        self.assertTrue(events[-1]["done"])
        for key in ("app", "bge", None):
            state = {k:"off" if k == key else "ready" for k in ("app", "bge")}
            self.assertEqual(self.run_request({"action": "start"}, state)[1], [key] if key else [])

    def test_status_extra_input_and_occupied_ports_never_start(self):
        for request in ({"action":"status"}, {"action":"stop"}, {"action":"start","cmd":"ignored"}, None):
            self.assertFalse(self.run_request(request, {"app":"off", "bge":"off"})[1])
        for lock, app in ((True,"other"),(True,"occupied"),(False,"off")):
            messages, commands = self.run_request({"action":"start"}, {"app":app,"bge":"off"}, lock)
            self.assertFalse(commands)
            self.assertIn(messages[0]["error"], ["busy","occupied"])

    def test_failed_model_stops_chain(self):
        output = []
        with (patch.object(launcher, "snapshot", return_value={"app":"off","bge":"off"}),
              patch.object(launcher, "start_lock", return_value=nullcontext(True)),
              patch.object(launcher, "probe", return_value="off"),
              patch.object(launcher, "spawn") as start):
            start.return_value.poll.return_value = 1
            launcher.handle({"action":"start"}, output.append)
        start.assert_called_once_with("bge")
        self.assertEqual(output[-1]["error"], "launch")
