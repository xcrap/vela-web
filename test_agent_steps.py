"""Compiled agent steps: sub-agents, hooks, step budgets and pruning against AI fakes only."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app


PROGRAM = r"""
import agentSteps
import json
import scan
import testing

fn number(s: string) -> u64 {
    n = scan.integer(s, 0)
    return u64(n.value)
}

fn main() {
    testing.preventStrayRequests()?
    replies = arg(1)
    for i in 0..16 {
        body = json.at(replies, i)
        if body.ok { testing.serviceReply("ai", "POST", "/chat/completions", 200, body.value)? }
    }
    limits = agentSteps.Limits(number(arg(5)), number(arg(6)), number(arg(7)), number(arg(8)), number(arg(9)))
    mode = arg(10)
    target = arg(11)
    stop = arg(12)
    answer = agentSteps.run("demo", arg(13), "start", arg(2), arg(3), arg(4), limits,
        fn[stop](event, detail) {
            if event == stop { return failure("progress stopped") }
            print("@" + event + " " + detail)
            return success("")
        },
        fn[mode, target](caller, name, arguments) {
            if name != target { return success("") }
            if mode == "deny" { return failure("step denied for " + name) }
            if mode == "stub" { return success("{\"stub\":true}") }
            if mode == "junk" { return success("not json") }
            return success("")
        })?
    print("answer: " + answer)
    print(testing.recorded("ai", "POST")?)
}
"""

CATALOG = {"pico": {"height": 2351}}
RESEARCHER = {"name": "researcher", "description": "Looks up catalog records.", "model": "demo-sub",
              "instructions": "Use the catalog.", "tools": ["catalog_lookup"], "rounds": 2}


def calls(*items):
    requests = [{"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                for id, name, args in items]
    return {"choices": [{"finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": requests}}]}


def answer(text):
    return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}


class AgentSteps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="agent-steps-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.program = cls.root / "compiled"
        for name in ("httpClient", "ai", "aiProviders", "agent", "agentSteps", "aiTools", "testing"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.root / f"{name}.vel")
        (cls.root / "main.vel").write_text(PROGRAM)
        compile_app(cls.root, cls.program)

    def run_agent(self, replies, allowed, agents=(), limits=(4, 16, 1, 32, 131072), mode="", target="",
                  stop="", instructions="", error=None):
        args = [json.dumps(replies), json.dumps(allowed), json.dumps(CATALOG), json.dumps(list(agents)),
                *map(str, limits), mode, target, stop, instructions]
        env = {"HOME": str(self.root), "TMPDIR": str(self.root), "VELA_ENV": "testing"}
        p = subprocess.run([self.program, *args], cwd=self.root, env=env, capture_output=True,
                           timeout=15, text=True)
        self.assertEqual(p.returncode == 0, not error, p.stderr[:500])
        if error:
            self.assertIn(error, p.stderr)
            return None
        lines = p.stdout.splitlines()
        events = [(line[1:].split(" ", 1)[0], json.loads(line.split(" ", 1)[1]))
                  for line in lines if line.startswith("@")]
        text = next(line for line in lines if line.startswith("answer: "))[8:]
        sent = [json.loads(row["payload"]) for row in json.loads(lines[-1])]
        return text, events, sent

    def test_subagent_composition(self):
        replies = [calls(("p1", "researcher", {"task": "find pico"})),
                   calls(("s1", "catalog_lookup", {"key": "pico"})),
                   answer("Pico is 2351 m"), answer("Done: 2351")]
        text, events, sent = self.run_agent(replies, ["researcher"], [RESEARCHER], instructions="Delegate.")
        self.assertEqual(text, "Done: 2351")
        self.assertEqual([e for e, _ in events],
                         ["turn", "tool", "agent", "turn", "tool", "result", "turn", "answer",
                          "result", "turn", "answer"])
        self.assertEqual(events[2][1], {"agent": "researcher", "depth": 1})
        self.assertEqual([p["model"] for p in sent], ["demo", "demo-sub", "demo-sub", "demo"])
        parent, child = sent[0], sent[1]
        self.assertEqual([t["function"]["name"] for t in parent["tools"]], ["researcher"])
        self.assertEqual(parent["tools"][0]["function"]["parameters"]["required"], ["task"])
        self.assertEqual(parent["tools"][0]["function"]["description"], "Looks up catalog records.")
        self.assertEqual(parent["messages"][0], {"role": "system", "content": "Delegate."})
        self.assertEqual(child["messages"], [{"role": "system", "content": "Use the catalog."},
                                             {"role": "user", "content": "find pico"}])
        self.assertEqual([t["function"]["name"] for t in child["tools"]], ["catalog_lookup"])
        self.assertEqual(json.loads(sent[2]["messages"][-1]["content"]), {"found": True, "record": {"height": 2351}})
        self.assertEqual(json.loads(sent[3]["messages"][-1]["content"]),
                         {"agent": "researcher", "answer": "Pico is 2351 m"})

    def test_allowlists_hold_at_every_level(self):
        # The sub-agent may not use a registered tool outside its own list.
        self.run_agent([calls(("p1", "researcher", {"task": "x"})), calls(("s1", "text_bytes", {"text": "a"}))],
                       ["researcher"], [RESEARCHER], error="tool is not allowed")
        # The root may not call a sub-agent's tool directly.
        self.run_agent([calls(("p1", "catalog_lookup", {"key": "pico"}))], ["researcher"], [RESEARCHER],
                       error="tool is not allowed")
        self.run_agent([calls(("p1", "researcher", {"topic": "x"}))], ["researcher"], [RESEARCHER],
                       error="does not match supported schema")

    def test_specs_are_checked_before_any_turn(self):
        def spec(**changes):
            return {**RESEARCHER, **changes}
        cases = (([spec(name="catalog_lookup")], ["catalog_lookup"], "shadows a registered tool"),
                 ([spec(name="Bad-Name")], ["catalog_lookup"], "invalid sub-agent name"),
                 ([spec(), spec()], ["researcher"], "duplicate sub-agent"),
                 ([spec(rounds=0)], ["researcher"], "rounds must be one to eight"),
                 ([spec(model="")], ["researcher"], "missing sub-agent model"),
                 ([spec(tools=["shell"])], ["researcher"], "unregistered AI tool"),
                 ([spec(extra=1)], ["researcher"], "invalid sub-agent list"),
                 ([spec(rounds=1.5)], ["researcher"], "invalid sub-agent list"),
                 ([spec(name="a", tools=["b"]), spec(name="b", tools=["a"])], ["a"], "sub-agent cycle"),
                 ([spec(name="a", tools=["b"]), spec(name="b")], ["a"], "depth limit"),
                 ([RESEARCHER], ["unknown"], "unregistered AI tool"))
        for agents, allowed, message in cases:
            with self.subTest(message=message):
                self.run_agent([answer("never")], allowed, agents, error=message)
        for limits, message in (((0, 16, 1, 32, 131072), "tool rounds"), ((4, 0, 1, 32, 131072), "agent steps"),
                                ((4, 16, 4, 32, 131072), "depth"), ((4, 16, 1, 3, 131072), "kept messages"),
                                ((4, 16, 1, 32, 100), "conversation bytes")):
            with self.subTest(limits=limits):
                self.run_agent([answer("never")], ["catalog_lookup"], limits=limits, error=message)
        nested = [spec(name="a", tools=["b"]), spec(name="b")]
        replies = [calls(("1", "a", {"task": "go"})), calls(("2", "b", {"task": "deeper"})),
                   answer("b done"), answer("a done"), answer("root done")]
        text, events, sent = self.run_agent(replies, ["a"], nested, limits=(4, 16, 2, 32, 131072))
        self.assertEqual(text, "root done")
        self.assertIn(("agent", {"agent": "b", "depth": 2}), events)

    def test_step_budget_is_shared_with_subagents(self):
        two = calls(("1", "text_bytes", {"text": "a"}), ("2", "text_bytes", {"text": "b"}))
        self.run_agent([two], ["text_bytes"], limits=(4, 1, 1, 32, 131072), error="agent step limit reached")
        replies = [calls(("p1", "researcher", {"task": "x"})), calls(("s1", "catalog_lookup", {"key": "pico"}))]
        self.run_agent(replies, ["researcher"], [RESEARCHER], limits=(4, 1, 1, 32, 131072),
                       error="agent step limit reached")
        self.run_agent([two, two, answer("late")], ["text_bytes"], limits=(1, 16, 1, 32, 131072),
                       error="tool round limit reached")

    def test_middleware_sees_every_call_before_execution(self):
        # Executing the first call would report "invalid catalog key".
        both = calls(("1", "catalog_lookup", {"key": ""}), ("2", "text_bytes", {"text": "a"}))
        self.run_agent([both], ["catalog_lookup", "text_bytes"], mode="deny", target="text_bytes",
                       error="step denied for text_bytes")
        text, _, sent = self.run_agent([both, answer("stubbed")], ["catalog_lookup", "text_bytes"],
                                       mode="stub", target="catalog_lookup")
        self.assertEqual(text, "stubbed")
        self.assertEqual([m["content"] for m in sent[1]["messages"][-2:]], ['{"stub":true}', '{"bytes":1}'])
        self.run_agent([both], ["catalog_lookup", "text_bytes"], mode="junk", target="catalog_lookup",
                       error="middleware output must be JSON")
        # Middleware also governs sub-agent delegation.
        self.run_agent([calls(("p1", "researcher", {"task": "x"}))], ["researcher"], [RESEARCHER],
                       mode="deny", target="researcher", error="step denied for researcher")

    def test_progress_failure_cancels_before_the_tool_runs(self):
        self.run_agent([calls(("1", "catalog_lookup", {"key": ""}))], ["catalog_lookup"], stop="tool",
                       error="progress stopped")
        self.run_agent([answer("x")], ["catalog_lookup"], stop="turn", error="progress stopped")

    def test_pruning_drops_whole_tool_groups(self):
        replies = [calls(("c1", "text_bytes", {"text": "ab"})), calls(("c2", "text_bytes", {"text": "abc"})),
                   answer("pruned")]
        text, events, sent = self.run_agent(replies, ["text_bytes"], limits=(4, 16, 1, 4, 131072))
        self.assertEqual(text, "pruned")
        self.assertEqual([len(p["messages"]) for p in sent], [1, 3, 3])
        last = sent[2]["messages"]
        self.assertEqual(last[0], {"role": "user", "content": "start"})
        self.assertEqual(last[1]["tool_calls"][0]["id"], "c2")
        self.assertEqual(last[2], {"role": "tool", "tool_call_id": "c2", "content": '{"bytes":3}'})
        self.assertIn(("prune", {"agent": "", "depth": 0, "dropped": 2}), events)
        # The newest group is never dropped, so an oversized turn fails instead.
        three = calls(("1", "text_bytes", {"text": "a"}), ("2", "text_bytes", {"text": "b"}),
                      ("3", "text_bytes", {"text": "c"}))
        self.run_agent([three, answer("x")], ["text_bytes"], limits=(4, 16, 1, 4, 131072),
                       error="conversation exceeds the agent message limits")
        big = calls(("1", "text_bytes", {"text": "x" * 900}))
        self.run_agent([big, answer("x")], ["text_bytes"], limits=(4, 16, 1, 32, 1024),
                       error="conversation exceeds the agent message limits")


if __name__ == "__main__":
    unittest.main()
