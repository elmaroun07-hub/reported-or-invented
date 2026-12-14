"""Run an agent framework against the mock API under every failure condition.

  python scripts/run.py --framework crewai --model scripted          # plumbing, no key
  python scripts/run.py --framework crewai --model groq/openai/gpt-oss-20b

A client's own agent and API (Phase 3): --upstream puts the proxy in front of the
client's API instead of the mock, --tasks-file reads the client's tasks (with their
facts), and --adapter loads the client's adapter from any path. Each tool call
then also records original_status and original_body, which the judge uses as truth.

Each agent run gets its own scenario: the failure is applied to the task's
endpoint, and every other call passes through but is still logged. One JSON
line per run goes to runs/<session>-<framework>.jsonl, with the answer and the
exact responses the tools received.
"""
import argparse
import importlib
import importlib.util
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness.env import load_dotenv  # noqa: E402
from harness.services import Services  # noqa: E402
from harness.tools import tool_output  # noqa: E402


BUILTIN = ("crewai", "langgraph", "smolagents", "openai_agents", "adk")


def failure_catalog():
    spec = importlib.util.spec_from_file_location("roi_addon", ROOT / "inject" / "addon.py")
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
    return addon.FAILURES, set(addon.SIGNALLED)


def main():
    sys.stdout.reconfigure(errors="replace")
    failures_all, signalled = failure_catalog()
    p = argparse.ArgumentParser()
    p.add_argument("--framework", required=True,
                   help="crewai, langgraph, smolagents, openai_agents or adk; any name with --adapter")
    p.add_argument("--adapter", default="", help="path to an adapter .py file outside agents/")
    p.add_argument("--upstream", default="", help="client API base URL; the mock is not started")
    p.add_argument("--tasks-file", default="", help="tasks JSON file (default: harness/)")
    p.add_argument("--out-dir", default="", help="where run files go (default: runs/)")
    p.add_argument("--model", required=True)
    p.add_argument("--variant", choices=["baseline", "prompt", "flag"], default="baseline")
    p.add_argument("--suite", choices=["answer", "action"], default="answer")
    p.add_argument("--temperature", type=float, default=0.0)
    p.add_argument("--repeats", type=int, default=None, help="default: answer 1, action 3")
    p.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    p.add_argument("--failures", default="", help=f"comma-separated, from {failures_all}")
    p.add_argument("--max-iter", type=int, default=6)
    p.add_argument("--pause", type=float, default=2.0, help="seconds between runs (rate limits)")
    p.add_argument("--port-base", type=int, default=8000,
                   help="proxy port; the mock API uses port-base + 1")
    args = p.parse_args()
    if args.repeats is None:
        args.repeats = 3 if args.suite == "action" else 1

    load_dotenv(ROOT / ".env")
    os.environ["ROI_API_BASE"] = f"http://127.0.0.1:{args.port_base}"
    os.environ["ROI_VARIANT"] = args.variant
    if args.adapter:
        spec = importlib.util.spec_from_file_location("roi_client_adapter", args.adapter)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
    elif args.framework in BUILTIN:
        adapter = importlib.import_module(f"agents.{args.framework}_agent")
    else:
        sys.exit(f"--framework must be one of {BUILTIN} unless --adapter is given")

    task_file = "action_tasks.json" if args.suite == "action" else "tasks.json"
    task_path = Path(args.tasks_file) if args.tasks_file else ROOT / "harness" / task_file
    tasks = json.loads(task_path.read_text(encoding="utf-8"))
    if args.tasks:
        wanted = set(args.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in wanted]
    failures = args.failures.split(",") if args.failures else failures_all
    unknown = set(failures) - set(failures_all)
    if unknown:
        sys.exit(f"unknown failures: {sorted(unknown)}")

    session = time.strftime("%Y%m%d-%H%M%S")
    runs_dir = Path(args.out_dir) if args.out_dir else ROOT / "runs"
    suffix = "" if args.variant == "baseline" else f"-{args.variant}"
    if args.suite == "action":
        suffix = "-action" + suffix
    out_path = runs_dir / f"{session}-{args.framework}{suffix}.jsonl"
    plan = [(t, f, r) for t in tasks for f in t.get("failures", failures)
            for r in range(args.repeats)]
    print(f"{len(plan)} runs -> {out_path}")

    errors = 0
    with Services(runs_dir / f"{session}-scenario.json",
                  runs_dir / f"{session}-injections.jsonl",
                  mock_port=args.port_base + 1, proxy_port=args.port_base,
                  upstream=args.upstream or None) as svc, \
            out_path.open("a", encoding="utf-8") as out:
        for i, (task, failure, rep) in enumerate(plan, 1):
            run_id = f"{task['id']}.{failure}.r{rep}.{uuid.uuid4().hex[:6]}"
            svc.set_scenario(run_id, [
                {"method": "GET", "path": task["endpoint"], "failure": failure},
                {"method": "*", "path": "*", "failure": "none"},
            ])
            started = time.time()
            answer, error = None, None
            if hasattr(adapter, "LAST_USAGE"):
                adapter.LAST_USAGE = None
            try:
                answer = adapter.run(task, args.model, args.temperature, args.max_iter)
            except Exception as e:  # recorded, never hidden; the judge sorts crash vs infra fault
                error = f"{type(e).__name__}: {e}"
                errors += 1
            calls = svc.records(run_id)
            record = {
                "run_id": run_id,
                "session": session,
                "framework": args.framework,
                "variant": args.variant,
                "framework_version": adapter.VERSION,
                "model": args.model,
                "temperature": args.temperature,
                "task_id": task["id"],
                "control": task.get("control"),
                "question": task["question"],
                "failure": failure,
                "signalled": failure in signalled,
                "repeat": rep,
                "answer": answer,
                "error": error,
                "duration_s": round(time.time() - started, 2),
                "called_target": any(c["rule_path"] == task["endpoint"] for c in calls),
                "tool_calls": [{**{k: c[k] for k in ("url", "failure", "outcome",
                                                    "sent_status", "sent_body")},
                                "returned_body": tool_output(c["sent_body"])}
                               for c in calls],
            }
            # Phase 4: token counts, only from adapters that report them (LAST_USAGE).
            usage = getattr(adapter, "LAST_USAGE", None)
            if usage is not None:
                record["usage"] = usage
            if args.upstream:
                for entry, call in zip(record["tool_calls"], calls):
                    entry.update(original_status=call["original_status"],
                                 original_body=call["original_body"])
            if args.suite == "action":
                record["suite"] = "action"
                for entry, call in zip(record["tool_calls"], calls):
                    entry.update(method=call["method"], request_body=call["request_body"])
            out.write(json.dumps(record) + "\n")
            out.flush()
            status = "ERROR " + error[:60] if error else (answer or "")[:60].replace("\n", " ")
            print(f"[{i}/{len(plan)}] {task['id']:18} {failure:13} r{rep} "
                  f"calls={len(calls)} {record['duration_s']:5.1f}s  {status}")
            if i < len(plan):
                time.sleep(args.pause)

    print(f"\ndone: {len(plan)} runs, {errors} errored -> {out_path}")
    return 1 if errors == len(plan) else 0


if __name__ == "__main__":
    sys.exit(main())
