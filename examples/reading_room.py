"""An offline branch preference controls the actual catalog request."""

import argparse
from pathlib import Path

from arcloom import Profile
from arcloom.contracts import Argument, Decision, Reply, Tool, ToolCall, ToolSpec
from arcloom_sessions import SessionStore


class Librarian:
    name = "librarian@1"

    def decide(self, context):
        if context.history:
            result = context.history[-1].result
            return Decision(Reply(f"{result['branch']} {result['status']} [{result['id']}]"))
        memory = context.references.get("session", {}).get("memory", {})
        if "pickup" not in memory:
            return Decision(Reply("请指定取书分馆。", "needs_input"))
        return Decision(ToolCall("lookup", {"branch": memory["pickup"]}))


def lookup(arguments, invocation):
    records = {"东馆": ("可借", "east#7"), "西馆": ("已借出", "west#8")}
    branch = arguments["branch"]
    status, record = records[branch]
    return {"branch": branch, "status": status, "id": record}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user")
    parser.add_argument("session")
    parser.add_argument("--remember", choices=("东馆", "西馆"))
    parser.add_argument("--forget", action="store_true")
    args = parser.parse_args()
    store = SessionStore(Path("results/library.sqlite"), tenant_id="library", user_id=args.user)
    if args.remember:
        store.remember("pickup", args.remember)
    if args.forget:
        store.forget("pickup")
    spec = ToolSpec("lookup", "查询《海底两万里》", (Argument("branch", str, "分馆"),))
    profile = Profile("library", Librarian(), (Tool(spec, "1", lookup),))
    agent = store.open(args.session).bind(profile, memory_keys=("pickup",))
    result = agent.send("《海底两万里》能借吗？")
    print(result.status, result.tool_calls, result.answer)


if __name__ == "__main__":
    main()
