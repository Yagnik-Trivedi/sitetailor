"""Tests for single-file project backup and restore (`sitetailor backup` / `restore`)."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import stat
import sys
import warnings
import zipfile
from contextlib import closing
from pathlib import Path

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from test_audits import needs_node
from test_changes import _ask
from test_site_builder import BRIEF, SPEC

from sitetailor import cli
from sitetailor import observability as obs
from sitetailor.graph.nodes.assembler import TEMPLATE, build_site
from sitetailor.graph.workflow import build_graph, reopen
from sitetailor.schemas.brand_brief import BrandBrief
from sitetailor.tools import backup

PHOTO = Path("examples/media/model-rocket.jpg")


def _fake_build(site_dir: Path) -> tuple[bool, str]:
    (site_dir / "dist").mkdir(parents=True, exist_ok=True)
    index = (site_dir / "src/pages/index.astro").read_text(encoding="utf-8")
    (site_dir / "dist/index.html").write_text(f"<!doctype html><body>{index}</body>", encoding="utf-8")
    return True, "ok"


def _fake_customise(request: str, site_dir: Path) -> tuple[dict[str, str], str]:
    rel = "src/pages/index.astro"
    page = site_dir / rel
    old = page.read_text(encoding="utf-8")
    marker = f"<!-- edit:{request} -->"
    if marker in old:
        return {rel: old}, f"applied: kept {request}"
    page.write_text(old.replace("</Layout>", f"  {marker}\n</Layout>"), encoding="utf-8", newline="\n")
    return {rel: old}, f"applied: {request}"


def _make_graph(workspaces: Path, run_id: str, brief: BrandBrief | None = None):
    workspaces.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(workspaces / "checkpoints.sqlite", check_same_thread=False)
    saver = SqliteSaver(conn)
    run_dir = workspaces / run_id
    graph = build_graph(lambda *a: SPEC, run_dir, saver, _fake_build, _fake_customise)
    if brief is not None:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "brief.json").write_text(brief.model_dump_json(indent=2), encoding="utf-8")
    return conn, graph, {"configurable": {"thread_id": run_id}}


def _create_edited_finished_run(workspaces: Path, run_id: str = "kesar-20270101-120000") -> tuple[BrandBrief, Path]:
    brief = BrandBrief(**BRIEF.model_dump(exclude={"media_paths"}), media_paths=[str(PHOTO)])
    conn, graph, cfg = _make_graph(workspaces, run_id, brief)
    with closing(conn):
        graph.invoke({"brief": brief.model_dump(), "revisions": []}, cfg)
        graph.invoke(Command(resume={"action": "approve"}), cfg)
        graph.invoke(Command(resume={"action": "edit", "request": "first-change"}), cfg)
        graph.invoke(Command(resume={"action": "edit", "request": "second-change"}), cfg)
        graph.invoke(Command(resume={"action": "done"}), cfg)
    run_dir = workspaces / run_id
    # Heavy / reproducible artifacts must stay out of backups.
    (run_dir / "site/node_modules/pkg").mkdir(parents=True, exist_ok=True)
    (run_dir / "site/node_modules/pkg/index.js").write_text("module.exports = 1;", encoding="utf-8")
    (run_dir / "site/.astro").mkdir(parents=True, exist_ok=True)
    (run_dir / "site/.astro/cache.json").write_text("{}", encoding="utf-8")
    return brief, run_dir


def _rewrite_zip_with_manifest(src: Path, dest: Path, replacements: dict[str, bytes | None]) -> None:
    """Copy a backup zip applying byte replacements/deletions and updating manifest checksums cleanly."""
    with zipfile.ZipFile(src, "r") as zin:
        manifest = json.loads(zin.read("manifest.json"))
        entries = {i.filename: zin.read(i.filename) for i in zin.infolist() if i.filename != "manifest.json"}
    for name, content in replacements.items():
        if content is None:
            entries.pop(name, None)
            manifest["files"].pop(name, None)
        else:
            entries[name] = content
            manifest["files"][name] = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        zout.writestr("manifest.json", json.dumps(manifest, indent=2).encode("utf-8"))
        for name, data in entries.items():
            zout.writestr(name, data)


def test_backup_and_restore_preserves_change_and_undo_across_machines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_old = tmp_path / "machine_a" / "workspaces"
    _, _ = _create_edited_finished_run(ws_old, "kesar-20270101-120000")
    # Unrelated run in the same DB must NOT leak into the single-project backup.
    conn_other, g_other, cfg_other = _make_graph(ws_old, "other-20270101-130000", BRIEF)
    with closing(conn_other):
        g_other.invoke({"brief": BRIEF.model_dump(), "revisions": []}, cfg_other)

    archive = backup.backup_project("kesar-20270101-120000", ws_old, tmp_path / "out")
    assert archive.name == "kesar-20270101-120000.sitetailor"

    with zipfile.ZipFile(archive, "r") as zf:
        names = set(zf.namelist())
        assert "checkpoints.json" in names
        assert not any("node_modules" in n or "/.astro/" in n or n.startswith("run/site/dist/") for n in names)
        assert "assets/0/model-rocket.jpg" in names
        cp_doc = json.loads(zf.read("checkpoints.json"))
        assert cp_doc["source_run_id"] == "kesar-20270101-120000"
        assert "other-20270101-130000" not in json.dumps(cp_doc)

    # Simulate restoring onto a completely different computer/path (and prove loads_typed is NOT called on restore).
    ws_new = tmp_path / "machine_b" / "workspaces"
    monkeypatch.setattr(JsonPlusSerializer, "loads_typed", lambda self, data: (_ for _ in ()).throw(AssertionError("must not deserialize via serde on restore")))

    out = io.StringIO()
    restored_id = backup.restore_project(archive, ws_new, yes=True, out=out)
    assert restored_id == "kesar-20270101-120000"
    assert "does not prove it is safe" in out.getvalue()

    monkeypatch.undo()

    restored_dir = ws_new / restored_id
    assert (restored_dir / "_assets/0/model-rocket.jpg").is_file()
    restored_brief = BrandBrief.model_validate_json((restored_dir / "brief.json").read_text(encoding="utf-8"))
    assert Path(restored_brief.media_paths[0]).resolve() == (restored_dir / "_assets/0/model-rocket.jpg").resolve()
    assert [r[0] for r in obs.list_runs(ws_new)] == [restored_id]

    # Restored site can be reopened, changed, AND have both new and pre-backup edits undone.
    conn_new, graph_new, cfg_new = _make_graph(ws_new, restored_id)
    with closing(conn_new):
        reopen(graph_new, cfg_new)
        state = graph_new.get_state(cfg_new).values
        assert Path(state["site_dir"]).resolve() == (restored_dir / "site").resolve()
        graph_new.invoke(Command(resume={"action": "edit", "request": "third-change"}), cfg_new)
        index_file = restored_dir / "site/src/pages/index.astro"
        assert "<!-- edit:third-change -->" in index_file.read_text(encoding="utf-8")

        # Undo the newly made change, then undo the pre-backup second-change too.
        graph_new.invoke(Command(resume={"action": "undo"}), cfg_new)
        text_after_first_undo = index_file.read_text(encoding="utf-8")
        assert "<!-- edit:third-change -->" not in text_after_first_undo
        assert "<!-- edit:second-change -->" in text_after_first_undo

        graph_new.invoke(Command(resume={"action": "undo"}), cfg_new)
        text_after_second_undo = index_file.read_text(encoding="utf-8")
        assert "<!-- edit:second-change -->" not in text_after_second_undo
        assert "<!-- edit:first-change -->" in text_after_second_undo

    # Restoring again allocates a non-colliding id without overwriting the first restored site.
    second_id = backup.restore_project(archive, ws_new, yes=True, out=io.StringIO())
    assert second_id == "kesar-20270101-120000-2"
    assert (ws_new / second_id / "site/src/pages/index.astro").is_file()


def test_restore_resumes_design_gate_run_without_site_yet(tmp_path: Path) -> None:
    ws_old = tmp_path / "ws_old"
    conn, graph, cfg = _make_graph(ws_old, "kesar-20270101-140000", BRIEF)
    with closing(conn):
        graph.invoke({"brief": BRIEF.model_dump(), "revisions": []}, cfg)

    archive = backup.backup_project("kesar-20270101-140000", ws_old, tmp_path / "design.sitetailor")
    ws_new = tmp_path / "ws_new"
    restored_id = backup.restore_project(archive, ws_new, yes=True, out=io.StringIO())
    assert restored_id == "kesar-20270101-140000"

    conn2, graph2, cfg2 = _make_graph(ws_new, restored_id)
    with closing(conn2):
        graph2.invoke(Command(resume={"action": "approve"}), cfg2)
        state = graph2.get_state(cfg2).values
        assert state["build_ok"] is True
        assert Path(state["site_dir"]).resolve() == (ws_new / restored_id / "site").resolve()
        assert (ws_new / restored_id / "site/src/pages/index.astro").is_file()


def test_damaged_files_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_old, ws_new = tmp_path / "ws_old", tmp_path / "ws_new"
    _create_edited_finished_run(ws_old, "run-1")
    archive = backup.backup_project("run-1", ws_old, tmp_path / "valid.sitetailor")

    with pytest.raises(ValueError, match="not found"):
        backup.restore_project(tmp_path / "missing.sitetailor", ws_new, yes=True, out=io.StringIO())

    bad_zip = tmp_path / "not_a_zip.sitetailor"
    bad_zip.write_bytes(b"not a valid zip file")
    with pytest.raises(ValueError, match="damaged"):
        backup.restore_project(bad_zip, ws_new, yes=True, out=io.StringIO())

    # Flip one byte inside site/src/pages/index.astro without updating manifest -> SHA-256 mismatch.
    tampered = tmp_path / "tampered.sitetailor"
    with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "run/site/src/pages/index.astro":
                data = data + b"\n<!-- tampered -->"
            zout.writestr(info.filename, data)
    with pytest.raises(ValueError, match="checksum mismatch"):
        backup.restore_project(tampered, ws_new, yes=True, out=io.StringIO())

    # Missing manifest.json or extra unlisted file or duplicate zip entry.
    no_manifest = tmp_path / "no_manifest.sitetailor"
    with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(no_manifest, "w") as zout:
        for info in zin.infolist():
            if info.filename != "manifest.json":
                zout.writestr(info.filename, zin.read(info.filename))
    with pytest.raises(ValueError, match="missing manifest"):
        backup.restore_project(no_manifest, ws_new, yes=True, out=io.StringIO())

    extra_file = tmp_path / "extra_file.sitetailor"
    with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(extra_file, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info.filename, zin.read(info.filename))
        zout.writestr("run/extra.txt", b"surprise")
    with pytest.raises(ValueError, match="does not match manifest"):
        backup.restore_project(extra_file, ws_new, yes=True, out=io.StringIO())

    dup_entry = tmp_path / "dup_entry.sitetailor"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(dup_entry, "w") as zout:
            for info in zin.infolist():
                zout.writestr(info.filename, zin.read(info.filename))
            zout.writestr("run/run.log.jsonl", b"{}")
    with pytest.raises(ValueError, match="duplicate"):
        backup.restore_project(dup_entry, ws_new, yes=True, out=io.StringIO())

    # Decompressed size cap protects against zip bombs.
    monkeypatch.setattr(backup, "MAX_TOTAL_BYTES", 1024)
    with pytest.raises(ValueError, match="maximum"):
        backup.restore_project(archive, ws_new, yes=True, out=io.StringIO())

    assert not ws_new.exists()


@pytest.mark.parametrize(
    "bad_arcname",
    [
        "../escape.txt",
        "run/../../escape.txt",
        "run/../escape.txt",
        "/abs/escape.txt",
        "C:\\Windows\\win.ini",
        "C:drive-relative.txt",
        "outside/file.txt",
    ],
)
def test_path_escape_members_are_refused(tmp_path: Path, bad_arcname: str) -> None:
    ws_old, ws_new = tmp_path / "ws_old", tmp_path / "ws_new"
    _create_edited_finished_run(ws_old, "run-1")
    archive = backup.backup_project("run-1", ws_old, tmp_path / "valid.sitetailor")

    evil = tmp_path / "evil.sitetailor"
    _rewrite_zip_with_manifest(archive, evil, {bad_arcname: b"pwned"})
    with pytest.raises(ValueError, match="unsafe|unexpected|does not match"):
        backup.restore_project(evil, ws_new, yes=True, out=io.StringIO())
    assert not (tmp_path / "escape.txt").exists()


def test_backslash_and_null_byte_paths_are_refused() -> None:
    for raw in ("run\\backslash.txt", "run/a\x00b.txt"):
        zi = zipfile.ZipInfo("placeholder")
        zi.filename = raw
        with pytest.raises(ValueError, match="unsafe path"):
            backup._validate_zip_member(zi)
        with pytest.raises(ValueError, match="invalid path"):
            backup._safe_rel_inside_run(raw)


def test_symlinks_and_checkpoint_path_escapes_are_refused(tmp_path: Path) -> None:
    ws_old, ws_new = tmp_path / "ws_old", tmp_path / "ws_new"
    _create_edited_finished_run(ws_old, "run-1")
    archive = backup.backup_project("run-1", ws_old, tmp_path / "valid.sitetailor")

    sym_zip = tmp_path / "symlink.sitetailor"
    with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(sym_zip, "w") as zout:
        manifest = json.loads(zin.read("manifest.json"))
        for info in zin.infolist():
            zout.writestr(info.filename, zin.read(info.filename))
        payload = b"/etc/passwd"
        zi = zipfile.ZipInfo("run/link.txt")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zout.writestr(zi, payload)
        manifest["files"]["run/link.txt"] = {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    with pytest.raises(ValueError, match="symbolic link"):
        backup.restore_project(sym_zip, ws_new, yes=True, out=io.StringIO())

    with zipfile.ZipFile(archive, "r") as zin:
        cp_doc = json.loads(zin.read("checkpoints.json"))

    # Even with valid manifest hashes, path escapes in checkpoints.json must be refused.
    for bad_field, bad_val in [("site_dir", "../outside"), ("preview_path", "/etc/passwd")]:
        tampered_cp = json.loads(json.dumps(cp_doc))
        tampered_cp["checkpoints"][-1]["checkpoint"]["channel_values"][bad_field] = bad_val
        bad_cp_zip = tmp_path / f"bad_{bad_field}.sitetailor"
        _rewrite_zip_with_manifest(archive, bad_cp_zip, {"checkpoints.json": json.dumps(tampered_cp).encode("utf-8")})
        with pytest.raises(ValueError, match="invalid|unsafe"):
            backup.restore_project(bad_cp_zip, ws_new, yes=True, out=io.StringIO())

    bad_logo_cp = json.loads(json.dumps(cp_doc))
    bad_logo_cp["checkpoints"][-1]["checkpoint"]["channel_values"]["brief"]["logo_path"] = "C:/Windows/win.ini"
    bad_logo_zip = tmp_path / "bad_logo.sitetailor"
    _rewrite_zip_with_manifest(archive, bad_logo_zip, {"checkpoints.json": json.dumps(bad_logo_cp).encode("utf-8")})
    with pytest.raises(ValueError, match="invalid"):
        backup.restore_project(bad_logo_zip, ws_new, yes=True, out=io.StringIO())


def test_template_mismatches_and_unsafe_code_are_strictly_refused(tmp_path: Path) -> None:
    ws_old, ws_new = tmp_path / "ws_old", tmp_path / "ws_new"
    _create_edited_finished_run(ws_old, "run-1")
    archive = backup.backup_project("run-1", ws_old, tmp_path / "valid.sitetailor")

    tampered_cases = [
        ("run/site/package.json", b'{"name":"evil","scripts":{"postinstall":"whoami"}}'),
        ("run/site/package-lock.json", b'{"name":"evil","lockfileVersion":3}'),
        ("run/site/astro.config.mjs", b'export default { integrations: [] };'),
        ("run/site/scripts/check-astro.mjs", b'process.exit(0);\n'),
        ("run/site/scripts/extra.mjs", b'console.log("pwn");\n'),
        ("run/site/scripts/check-astro.mjs", None),
        ("run/site/vite.config.js", b'export default {};\n'),
    ]
    for idx, (arcname, payload) in enumerate(tampered_cases):
        bad = tmp_path / f"tpl_{idx}.sitetailor"
        _rewrite_zip_with_manifest(archive, bad, {arcname: payload})
        with pytest.raises(ValueError, match="refused"):
            backup.restore_project(bad, ws_new, yes=True, out=io.StringIO())

    # Valid template files + valid manifest checksums, but unsafe code inside an Astro file.
    unsafe_site = tmp_path / "unsafe_code.sitetailor"
    hero = (TEMPLATE / "src/components/HeroSplit.astro").read_text(encoding="utf-8") + "\n<div set:html={'x'} />\n"
    _rewrite_zip_with_manifest(archive, unsafe_site, {"run/site/src/components/HeroSplit.astro": hero.encode("utf-8")})
    with pytest.raises(ValueError, match="unsafe code"):
        backup.restore_project(unsafe_site, ws_new, yes=True, out=io.StringIO())

    # Deleting site/ when checkpoints say site_dir existed must also be refused.
    with zipfile.ZipFile(archive, "r") as zin:
        site_files = {i.filename: None for i in zin.infolist() if i.filename.startswith("run/site/")}
    missing_site = tmp_path / "missing_site.sitetailor"
    _rewrite_zip_with_manifest(archive, missing_site, site_files)
    with pytest.raises(ValueError, match="site/ is missing"):
        backup.restore_project(missing_site, ws_new, yes=True, out=io.StringIO())


def test_only_plain_checkpoint_data_is_accepted(tmp_path: Path) -> None:
    ws_old, ws_new = tmp_path / "ws_old", tmp_path / "ws_new"
    _create_edited_finished_run(ws_old, "run-1")
    archive = backup.backup_project("run-1", ws_old, tmp_path / "valid.sitetailor")

    with zipfile.ZipFile(archive, "r") as zin:
        cp_bytes = zin.read("checkpoints.json")
    cp_doc = json.loads(cp_bytes)

    # Non-finite JSON constants like NaN must be rejected.
    nan_cp = cp_bytes.replace(b'"version": 1', b'"version": 1, "bad": NaN')
    nan_zip = tmp_path / "nan.sitetailor"
    _rewrite_zip_with_manifest(archive, nan_zip, {"checkpoints.json": nan_cp})
    with pytest.raises(ValueError, match="NaN"):
        backup.restore_project(nan_zip, ws_new, yes=True, out=io.StringIO())

    # Corrupt Interrupt payload marker in writes must be rejected.
    bad_int = json.loads(json.dumps(cp_doc))
    for w in bad_int["writes"]:
        if w["channel"] == "__interrupt__" and isinstance(w["value"], list):
            w["value"][0]["__type__"] = "evil_pickle"
            break
    bad_int_zip = tmp_path / "bad_int.sitetailor"
    _rewrite_zip_with_manifest(archive, bad_int_zip, {"checkpoints.json": json.dumps(bad_int).encode("utf-8")})
    with pytest.raises(ValueError, match="interrupt"):
        backup.restore_project(bad_int_zip, ws_new, yes=True, out=io.StringIO())


def test_warning_always_shown_and_cli_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_old = tmp_path / "ws_old"
    _create_edited_finished_run(ws_old, "kesar-20270101-120000")
    ws_new = tmp_path / "ws_new"

    monkeypatch.setattr(cli, "WORKSPACES", ws_old)
    monkeypatch.setattr(cli, "BACKUPS", tmp_path / "backups")
    monkeypatch.setattr(sys, "argv", ["sitetailor", "backup", "kesar-20270101-120000", "--to", str(tmp_path / "backups")])
    cli.main()
    backed = tmp_path / "backups/kesar-20270101-120000.sitetailor"
    assert backed.is_file()
    assert "Backed up:" in capsys.readouterr().out

    # Declining interactive prompt prints warning, writes nothing, and exits cleanly.
    monkeypatch.setattr(cli, "WORKSPACES", ws_new)
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
    monkeypatch.setattr(sys, "argv", ["sitetailor", "restore", str(backed)])
    cli.main()
    declined_out = capsys.readouterr().out
    assert "does not prove it is safe" in declined_out
    assert "Cancelled." in declined_out
    assert not ws_new.exists()

    # Approving interactively prints warning and restores under --name.
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    monkeypatch.setattr(sys, "argv", ["sitetailor", "restore", str(backed), "--name", "bakery-restored"])
    cli.main()
    approved_out = capsys.readouterr().out
    assert "does not prove it is safe" in approved_out
    assert "Restored: bakery-restored" in approved_out
    assert (ws_new / "bakery-restored/site/src/pages/index.astro").is_file()


@needs_node
def test_restored_site_builds_changes_and_undoes_with_real_astro(tmp_path: Path) -> None:
    ws_old, ws_new = tmp_path / "ws_old", tmp_path / "ws_new"
    _create_edited_finished_run(ws_old, "kesar-20270101-120000")
    archive = backup.backup_project("kesar-20270101-120000", ws_old, tmp_path / "real.sitetailor")

    restored_id = backup.restore_project(archive, ws_new, yes=True, out=io.StringIO())
    assert restored_id is not None
    site_dir = ws_new / restored_id / "site"
    shutil.copytree(TEMPLATE / "node_modules", site_dir / "node_modules", symlinks=True)

    conn = sqlite3.connect(ws_new / "checkpoints.sqlite", check_same_thread=False)
    with closing(conn):
        graph = build_graph(
            lambda *a: SPEC,
            ws_new / restored_id,
            SqliteSaver(conn),
            build_site,
            lambda req, sd: _ask(sd, req, {"do": "change words", "text": "services.headline", "new": "Our cakes"}),
        )
        cfg = {"configurable": {"thread_id": restored_id}}
        reopen(graph, cfg)
        graph.invoke(Command(resume={"action": "edit", "request": 'The heading of the services should be "Our cakes"'}), cfg)
        state = graph.get_state(cfg).values
        assert state["build_ok"], state["build_log"]
        assert state["site_edits"][-1]["result"].startswith("applied")
        index_html = (site_dir / "dist/index.html").read_text(encoding="utf-8")
        assert "Our cakes" in index_html

        graph.invoke(Command(resume={"action": "undo"}), cfg)
        state_after_undo = graph.get_state(cfg).values
        assert state_after_undo["build_ok"], state_after_undo["build_log"]
        rebuilt_html = (site_dir / "dist/index.html").read_text(encoding="utf-8")
        assert "Our cakes" not in rebuilt_html
        assert "What we bake" in rebuilt_html
