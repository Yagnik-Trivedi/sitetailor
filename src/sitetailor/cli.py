"""CLI entrypoint.

  sitetailor doctor                what this computer still needs, and how to fix it
  sitetailor demo                  try a full run on saved answers: no Ollama, no graphics card
  sitetailor studio                the same on a page in the browser: describe, watch, approve
  sitetailor smoke                 check model load/unload and VRAM on this machine
  sitetailor run <brief.json>      start a run: missing details -> design proposal -> approval -> site build -> change requests
  sitetailor resume <run_id>       continue a run that was left at a gate
  sitetailor reopen <run_id>       change a site that was finished
  sitetailor refine <run_id>       re-run audits + the refinement loop on a run's built site
  sitetailor backup <run_id>       save one project and its undo history as a single file
  sitetailor restore <file>        restore a backed-up project on this computer
"""
import argparse
import os
import re
import sqlite3
import sys
import time
import webbrowser
from pathlib import Path

WORKSPACES = Path(os.environ.get("SITETAILOR_WORKSPACES", "workspaces"))
EXPORTS = Path("exports")
BACKUPS = Path("backups")


def _vram(config, run_dir=None):
    from sitetailor.demo import SavedAnswers, is_demo
    from sitetailor.llm.vram_manager import VramManager, load_models
    if is_demo(run_dir):
        return VramManager(SavedAnswers(), load_models(config), run_dir)
    from sitetailor.llm.ollama_client import OllamaClient
    return VramManager(OllamaClient(), load_models(config), run_dir)


def smoke(config: str) -> None:
    vram = _vram(config)
    for role in vram.models:
        with vram.stage(f"smoke-{role}", role) as generate:
            print(f"[{role}] {generate('Reply with just: OK').strip()[:60]}")
    print(f"\n{'stage':<16}{'model':<22}{'sec':>8}{'peak VRAM MB':>14}")
    for s in vram.stats:
        print(f"{s.stage:<16}{s.model:<22}{s.seconds:>8}{s.peak_vram_mb:>14}")
    left = vram.client.loaded()
    print("\nStill loaded:", [m.name for m in left] or "none (good)")


def _stages(run_dir: Path, config: str):
    """Model-backed stage functions, each in its own VRAM stage (fresh context, no history)."""
    from sitetailor.demo import is_demo
    from sitetailor.graph.nodes import critic
    from sitetailor.graph.nodes.assembler import build_site
    from sitetailor.graph.nodes.changes import customise
    from sitetailor.graph.nodes.code_builder import build_edits
    from sitetailor.graph.nodes.design_director import propose
    from sitetailor.graph.nodes.refine import refine
    from sitetailor.graph.nodes.supervisor import plan_scope
    from sitetailor.graph.nodes.translator import translate
    from sitetailor.graph.workflow import load_pipeline

    vram, pipe = _vram(config, run_dir), load_pipeline()

    def propose_fn(brief, feedback, previous):
        with vram.stage("design", "design") as generate:
            return propose(generate, brief, feedback, previous, max_tries=pipe["design"]["max_tries"])

    def translate_fn(brief, spec, codes, feedback, previous):
        with vram.stage("translate", "translator") as generate:
            return {c: translate(generate, brief, spec, c, feedback, (previous or {}).get(c)) for c in codes}

    def patch(issue, failed):
        """One fresh coder session per round: only the issue, the files in scope and the edit skill."""
        request = f"Fix this problem found by an automated check or a design review: {issue}"
        if failed:
            request += "\nFixes that already failed for this problem (do not repeat them):\n- " + "\n- ".join(failed[-3:])
        site_dir = run_dir / "site"
        with vram.stage("patch", "coder") as generate:
            scope = plan_scope(generate, request, site_dir)
            print(f"  patch scope: {', '.join(scope.allowed_paths)}")
            return build_edits(generate, request, site_dir, scope), scope.allowed_paths

    def top_issue(shots, ignore):
        with vram.stage("critic", pipe["refinement"]["critic_role"]) as generate:
            return critic.top_issue(generate, shots, ignore)

    def judge(issue, a, b):
        with vram.stage("critic", pipe["refinement"]["critic_role"]) as generate:
            return critic.judge(generate, issue, a, b)

    def refine_fn(site_dir, out, audit=None, use_critic=True):
        """audit / use_critic: overrides for the benchmark harness (record the first audit, skip the critic)."""
        use_critic = use_critic and not is_demo(run_dir)  # it judges fresh screenshots, so its answers cannot be saved
        has_critic = use_critic and pipe["refinement"]["critic_role"] in vram.models
        if not has_critic and use_critic:
            print("  no critic model configured (config/models.yaml): fixing deterministic issues only")
        print("Auditing and refining the site...")
        report, rounds = refine(site_dir, out, patch=patch, build=build_site,
                                critic=(top_issue, judge) if has_critic else None,
                                cfg={**pipe["refinement"], "gates": pipe["gates"]}, **({"audit": audit} if audit else {}))
        for r in rounds:
            print(f"  round {r['round']} [{r['kind']}] {r['result']}: {r['issue'][:100]}"
                  + (f" ({r['reason'][:120]})" if r.get("reason") else ""))
        return report, rounds

    def customise_fn(request, site_dir):
        with vram.stage("customise", "coder") as generate:
            return customise(generate, request, site_dir)

    return vram, propose_fn, customise_fn, refine_fn, translate_fn


def _graph(run_dir: Path, config: str):
    from langgraph.checkpoint.sqlite import SqliteSaver

    from sitetailor.graph.nodes.assembler import build_site
    from sitetailor.graph.nodes.looks import drafts, other_looks
    from sitetailor.graph.workflow import build_graph

    vram, propose_fn, customise_fn, refine_fn, translate_fn = _stages(run_dir, config)

    def looks_fn(brief, spec):
        with vram.stage("looks", "design") as generate:
            return other_looks(generate, brief, spec)

    WORKSPACES.mkdir(exist_ok=True)
    conn = sqlite3.connect(WORKSPACES / "checkpoints.sqlite", check_same_thread=False)
    return build_graph(propose_fn, run_dir, SqliteSaver(conn), build_site, customise_fn, refine_fn, translate_fn,
                       looks_fn, lambda *a: drafts(*a, build=build_site)), vram


def refine_run(run_id: str, config: str) -> None:
    """Re-run audits + the refinement loop on an existing run's built site (e.g. after manual edits)."""
    from sitetailor.graph.nodes.assembler import build_site
    from sitetailor.graph.nodes.refine import save

    run_dir = WORKSPACES / run_id
    vram, _, _, refine_fn, _ = _stages(run_dir, config)
    ok, log = build_site(run_dir / "site")
    if not ok:
        print(f"Build failed; the loop will try to fix it first.\n{log[-800:]}")
    report, rounds = refine_fn(run_dir / "site", run_dir)
    save(run_dir, report, rounds)
    print("All gates passed." if report.passed else "Open issues:\n  " + "\n  ".join(report.issues()))
    print(f"Report: {run_dir / 'audit.json'}")
    for s in vram.stats:
        print(f"  {s.stage}: {s.seconds}s, peak VRAM {s.peak_vram_mb} MB, {s.calls} call(s), max prompt {s.max_prompt_tokens}")


def _drive(run_id: str, inp, config: str) -> None:
    from langgraph.types import Command

    from sitetailor.demo import CHANGES, is_demo

    run_dir = WORKSPACES / run_id
    graph, vram = _graph(run_dir, config)
    cfg = {"configurable": {"thread_id": run_id}}
    if inp is not None:
        graph.invoke(inp, cfg)
    while True:
        pending = [i for t in graph.get_state(cfg).tasks for i in t.interrupts]
        if not pending:
            break
        gate = pending[0].value
        if gate.get("gate") == "site":  # runs paused before the site gate existed have no "gate" key
            decision = _site_decision(gate, CHANGES if is_demo(run_dir) else [])
        else:
            decision = _design_decision(gate, can_edit=not is_demo(run_dir))
        if decision is None:
            print(f"Paused. Continue with: sitetailor resume {run_id}")
            return
        graph.invoke(Command(resume=decision), cfg)
    state = graph.get_state(cfg).values
    print(f"Run {run_id}: {state.get('status')}. Files in {run_dir}")
    for s in vram.stats:
        print(f"  {s.stage}: {s.seconds}s, peak VRAM {s.peak_vram_mb} MB, {s.calls} model call(s), max prompt {s.max_prompt_tokens} tokens")


def _design_decision(gate, can_edit=True):
    options, chosen = gate.get("options") or [gate], {}
    while True:
        for n, o in enumerate(options, 1):
            preview = Path(o["preview_path"]).resolve()
            print(f"\nDesign proposal {f'{n} ' if len(options) > 1 else ''}ready: {preview}")
            webbrowser.open(preview.as_uri())
        choice = input(f"[a]pprove  {'[e]dit  ' if can_edit else ''}[r]eject  [q]uit and resume later > ").strip().lower()[:1]
        if choice == "q":
            return None
        if len(options) > 1 and (choice == "a" or choice == "e" and can_edit):
            n = input(f"Which design, 1 to {len(options)}? > ").strip()
            if n not in map(str, range(1, len(options) + 1)):
                continue
            chosen = {"choice": int(n) - 1}
        if choice == "e" and can_edit:
            return chosen | {"action": "edit", "feedback": input("What should change? > ")}
        if choice in ("a", "r"):
            return chosen | {"action": {"a": "approve", "r": "reject"}[choice]}


def _site_decision(gate, known=()):
    """known: the requests a demo has saved answers for; picked by number."""
    site = Path(gate["site_dir"]).resolve()
    for e in gate["site_edits"][-1:]:
        print(f"\nLast change '{e['request']}': {e['result']}")
    if gate.get("audit_passed") is not None:
        print("\nAudits: all gates passed" if gate["audit_passed"] else
              "\nAudits: open issues (see audit.json):\n  " + "\n  ".join(i[:160] for i in gate["audit_issues"]))
        if gate.get("unchecked"):
            print("  (checked before your latest changes)")
    if gate["build_ok"]:
        print(f"\nSite built: {site / 'dist'}\nPreview it with:  cd {site}; npm run preview")
    else:
        print(f"\nBuild FAILED. Last output:\n{gate['build_log'][-1500:]}")
    if known:
        print("\nChanges you can try in the demo:\n" + "\n".join(f"  {n}. {c}" for n, c in enumerate(known, 1)))
    req = input(f"{'Number of a change' if known else 'Describe a change to the site'} ({'u = undo the last change, ' if gate.get('can_undo') else ''}{'c = build again, ' if not gate['build_ok'] else 'c = check again, ' if gate.get('unchecked') else ''}[enter] = done, q = quit and resume later) > ").strip()
    if known and req.isdecimal() and 1 <= int(req) <= len(known):
        req = known[int(req) - 1]
    if req.lower() == "q":
        return None
    if req.lower() in ("u", "c"):
        return {"action": {"u": "undo", "c": "check"}[req.lower()]}
    return {"action": "edit", "request": req} if req else {"action": "done"}


def save_site(run_id: str, config: str, to: str) -> None:
    from sitetailor.tools.export import export

    if not (WORKSPACES / run_id).is_dir():
        raise SystemExit(f"There is no run called {run_id}. See: sitetailor runs")
    state = _graph(WORKSPACES / run_id, config)[0].get_state({"configurable": {"thread_id": run_id}}).values
    try:
        print(f"Saved: {export(state, run_id, to).resolve()}")
    except ValueError as e:
        raise SystemExit(f"Not saved: {e}.") from e


def backup_run(run_id: str, to: str) -> None:
    from sitetailor.tools.backup import backup_project

    try:
        out = backup_project(run_id, WORKSPACES, to)
    except ValueError as e:
        raise SystemExit(f"Not backed up: {e}.") from e
    print(f"Backed up: {out.resolve()}")


def restore_run(archive: str, name: str | None, yes: bool) -> None:
    from sitetailor.tools.backup import restore_project

    try:
        run_id = restore_project(archive, WORKSPACES, name=name, yes=yes)
    except ValueError as e:
        raise SystemExit(f"Not restored: {e}.") from e
    if run_id is None:
        print("Cancelled.")
        return
    print(f"Restored: {run_id} (files in {(WORKSPACES / run_id).resolve()})\nOpen it again with: sitetailor reopen {run_id}  or  sitetailor resume {run_id}")


def reopen_run(run_id: str, config: str) -> None:
    from sitetailor.graph.workflow import reopen

    if not (WORKSPACES / run_id).is_dir():
        raise SystemExit(f"There is no run called {run_id}. See: sitetailor runs")
    try:
        reopen(_graph(WORKSPACES / run_id, config)[0], {"configurable": {"thread_id": run_id}})
    except ValueError as e:
        raise SystemExit(f"Not opened: {e}.") from e
    _drive(run_id, None, config)


def run_name(brief) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", brief.company_name.lower()).strip("-")[:30] or "site"
    return f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"


def run(brief_path: str, config: str) -> None:
    from sitetailor.intake import complete
    from sitetailor.schemas.brand_brief import BrandBrief

    brief = BrandBrief.model_validate_json(Path(brief_path).read_text(encoding="utf-8"))
    asked = sys.stdin.isatty()  # a script or a pipe has nobody to answer
    if asked:
        brief = complete(brief)
    run_id = run_name(brief)
    if asked:  # so the answers can be used again
        (WORKSPACES / run_id).mkdir(parents=True, exist_ok=True)
        (WORKSPACES / run_id / "brief.json").write_text(brief.model_dump_json(indent=2), encoding="utf-8")
        print(f"Brief with your answers: {WORKSPACES / run_id / 'brief.json'}")
    print(f"Run {run_id}: generating design proposal...")
    _drive(run_id, {"brief": brief.model_dump(), "revisions": []}, config)


def demo(config: str) -> None:
    from sitetailor.demo import BRIEF
    from sitetailor.schemas.brand_brief import BrandBrief

    brief = BrandBrief.model_validate_json(BRIEF.read_text(encoding="utf-8"))
    run_id = f"demo_{time.strftime('%Y%m%d-%H%M%S')}"
    print(f"Demo run {run_id}: a website for {brief.company_name}, a made-up bakery.\n"
          "The AI's answers were saved earlier; the approval, the build and the checks happen now, on this computer.")
    _drive(run_id, {"brief": brief.model_dump(), "revisions": []}, config)


def main() -> None:
    p = argparse.ArgumentParser(prog="sitetailor")
    p.add_argument("--config", default="config/models.yaml")
    p.add_argument("--model", default=os.environ.get("SITETAILOR_MODEL"), metavar="NAME",
                   help="use this Ollama model for everything instead of --config, e.g. qwen3.5:4b (or set SITETAILOR_MODEL)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("smoke", help="load/unload each model once and report VRAM + time")
    sub.add_parser("doctor", help="what this computer still needs, and how to fix it")
    sub.add_parser("demo", help="try a full run on saved answers, without Ollama or a graphics card")
    st = sub.add_parser("studio", help="make a site on a page in the browser, only on this computer")
    st.add_argument("--port", type=int, default=8765)
    st.add_argument("--no-open", action="store_true", help="do not open the browser")
    r = sub.add_parser("run", help="start a run from a brief JSON file")
    r.add_argument("brief")
    s = sub.add_parser("resume", help="continue a paused run")
    s.add_argument("run_id")
    o = sub.add_parser("reopen", help="change a site that was finished")
    o.add_argument("run_id")
    f = sub.add_parser("refine", help="re-run audits + refinement on a run's built site")
    f.add_argument("run_id")
    x = sub.add_parser("export", help="save a finished site as a folder that opens with a double click")
    x.add_argument("run_id")
    x.add_argument("--to", default=str(EXPORTS), help="make the folder in here (default: exports)")
    bk = sub.add_parser("backup", help="save one project and its undo history as a single file")
    bk.add_argument("run_id")
    bk.add_argument("--to", default=str(BACKUPS), help="file path or folder for the backup (default: backups)")
    rs = sub.add_parser("restore", help="restore a project from a backup file")
    rs.add_argument("archive")
    rs.add_argument("--name", help="run id to restore under (default: from backup, or -2 if taken)")
    rs.add_argument("--yes", "-y", action="store_true", help="restore without asking interactively after showing the warning")
    ls = sub.add_parser("runs", help="list recent runs with their status, newest first")
    ls.add_argument("--failed", action="store_true", help="only runs that failed")
    a = p.parse_args()
    a.config = a.model or a.config
    from sitetailor.observability import init_reporting, list_runs
    if a.cmd == "runs":
        for run_id, when, status in list_runs(WORKSPACES, a.failed):
            print(f"{when}  {run_id:<44} {status}")
        return
    if a.cmd == "doctor":
        from sitetailor.doctor import doctor
        sys.exit(0 if doctor(a.config) else 1)
    init_reporting()
    if a.cmd == "smoke":
        smoke(a.config)
    elif a.cmd == "demo":
        demo(a.config)
    elif a.cmd == "studio":
        from sitetailor.studio.server import studio
        studio(a.config, a.port, not a.no_open)
    elif a.cmd == "run":
        run(a.brief, a.config)
    elif a.cmd == "export":
        save_site(a.run_id, a.config, a.to)
    elif a.cmd == "backup":
        backup_run(a.run_id, a.to)
    elif a.cmd == "restore":
        restore_run(a.archive, a.name, a.yes)
    elif a.cmd == "reopen":
        reopen_run(a.run_id, a.config)
    elif a.cmd == "refine":
        refine_run(a.run_id, a.config)
    else:
        print(f"Resuming {a.run_id}...")
        _drive(a.run_id, None, a.config)


if __name__ == "__main__":
    main()
