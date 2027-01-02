"""sitetailor studio: the same run as in the terminal, on a page in the browser. Only on this computer (127.0.0.1).
Runs, the approval gate and saved progress are the terminal's own, so a run can move between the two."""
import base64
import binascii
import json
import re
import shutil
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from pydantic import ValidationError

from sitetailor import cli
from sitetailor.assets.brand_importer import check_image
from sitetailor.demo import BRIEF, CHANGES, is_demo
from sitetailor.graph.workflow import reopen
from sitetailor.observability import list_runs, read_log
from sitetailor.schemas.brand_brief import (
    BrandBrief,
    Register,
    list_items,
    register_table,
)
from sitetailor.schemas.translation import LANGUAGES
from sitetailor.tools.browser import _Server, serve
from sitetailor.tools.export import export

HERE = Path(__file__).parent
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css"),
         "/icon.svg": ("icon.svg", "image/svg+xml"), "/anek-latin.woff2": ("anek-latin.woff2", "font/woff2")}
MAX_BODY = 150 * 2**20  # photos travel as base64, a third larger than the files
NEEDED = {"company_name": "the name of the business", "business_summary": "what the business does", "location": "where it is",
          "theme": "how the site should feel"}
OPTIONAL = ("about", "services", "contact_details", "enquiry_email", "enquiry_whatsapp", "enquiry_questions", "testimonials", "languages", "bold_colour", "catalogue_kind", "action_label", "action_url")
STEP = {"design_director": 0, "hitl_design_gate": 1, "assemble": 2, "build": 2, "refine": 3, "site_gate": 4, "customise": 4, "undo": 4}
PAGE_CSP = ("default-src 'self'; img-src 'self' blob:; frame-src 'self' http://127.0.0.1:*; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")
# the proposal holds the model's words: it may show them and load its fonts, never run anything
PREVIEW_CSP = ("sandbox; default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
               "font-src https://fonts.gstatic.com; frame-ancestors 'self'")


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _photo(folder: Path, name: str, data: str) -> Path:
    """An uploaded picture under its own file name: the words in it choose the service it belongs to."""
    stem = re.sub(r"[^\w-]+", "-", Path(name).stem).strip("-") or "photo"
    path, n = folder / f"{stem}{Path(name).suffix.lower()}", 2
    while path.exists():
        path, n = folder / f"{stem}-{n}{path.suffix}", n + 1
    folder.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(data, validate=True))
    return check_image(str(path), allow_svg=folder.name == "logo").resolve()


def _table(pasted: str, file: dict | None) -> Register | None:
    if not file:
        return register_table(pasted)
    if pasted.strip():
        raise ValueError("the list of work: paste the rows or choose a file, not both")
    data = base64.b64decode(file["data"], validate=True)
    if b"\0" in data and not data.startswith((b"\xff\xfe", b"\xfe\xff")):  # .xlsx and the like
        raise ValueError(f"{Path(file['name']).name}: this is not a CSV file. Open it, copy the rows and paste them instead")
    for code in ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1252"):  # Excel writes any of the three
        try:
            return register_table(data.decode(code))
        except UnicodeDecodeError:
            continue
    raise ValueError(f"{Path(file['name']).name}: the text could not be read. Copy the rows and paste them instead")


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def _item_photos(brief: BrandBrief, pictures: list[dict], folder: Path) -> None:
    """Each picture goes to the item its file is named after ("chocolate-cake.jpg"); one that fits none is said, not dropped."""
    items = [i for g in brief.catalogue for i in g.items]
    for x in pictures:
        file = [w for w in _words(Path(x["name"]).stem) if not w.isdigit()]
        fits = [i for i in items if (own := [w for w in _words(i.name) if not w.isdigit()]) and set(own) <= set(file)]
        best = max(fits, key=lambda i: len(_words(i.name)), default=None)
        if best is None:
            raise ValueError(f"no item on the list is called like the photo {Path(x['name']).name}")
        if best.photo:
            raise ValueError(f"{best.name}: there are two photos of it, {Path(x['name']).name} is the second")
        best.photo = str(_photo(folder, x["name"], x["data"]))


class Studio:
    def __init__(self, config: str):
        self.config, self.lock = config, threading.RLock()
        self.graphs, self.errors, self.sites = {}, {}, {}
        self.job: tuple[str, threading.Thread] | None = None

    def _busy(self) -> str | None:
        return self.job[0] if self.job and self.job[1].is_alive() else None

    def _state(self, run_id: str):
        run_dir = cli.WORKSPACES / run_id
        if not re.fullmatch(r"[\w-]+", run_id) or not run_dir.is_dir():
            raise Refused(404, "There is no such site.")
        with self.lock:
            if run_id not in self.graphs:
                self.graphs[run_id] = cli._graph(run_dir, self.config)[0]
        cfg = {"configurable": {"thread_id": run_id}}
        return self.graphs[run_id], cfg, self.graphs[run_id].get_state(cfg)

    def _work(self, run_id: str, graph, cfg, inp) -> None:
        """One job at a time: the graphics card holds one model."""
        with self.lock:
            if self._busy():
                raise Refused(409, "Another step is still running. Wait until it is finished.")
            self.errors.pop(run_id, None)

            def job():
                try:
                    graph.invoke(inp, cfg)
                except Exception as e:  # noqa: BLE001 (shown on the page; the run log has the trace)
                    self.errors[run_id] = f"{type(e).__name__}: {e}"[:600]
            thread = threading.Thread(target=job, daemon=True)
            self.job = (run_id, thread)
            thread.start()

    def create(self, form: dict) -> dict:
        with self.lock:
            if self._busy():
                raise Refused(409, "Another site is being made. Wait until it is finished.")
            if form.get("demo") is True:
                brief, run_id = BrandBrief.model_validate_json(BRIEF.read_text(encoding="utf-8")), f"demo_{time.strftime('%Y%m%d-%H%M%S')}"
                (cli.WORKSPACES / run_id).mkdir(parents=True)
            else:
                brief, run_id = self._brief(form)
            graph, cfg, _ = self._state(run_id)
            self._work(run_id, graph, cfg, {"brief": brief.model_dump(), "revisions": []})
        return {"id": run_id}

    def _brief(self, form: dict) -> tuple[BrandBrief, str]:
        """The form's answers and pictures; a file path from the page is never used."""
        for key, what in NEEDED.items():
            if not str(form.get(key) or "").strip():
                raise Refused(400, f"Please fill in {what}.")
        values = {k: v.strip() if isinstance(v, str) else v for k, v in form.items() if k in (*NEEDED, *OPTIONAL) and v not in ("", None, [])}
        run_dir = None
        try:
            work = form.get("projects") or []
            brief = BrandBrief(**values, register_of_work=_table(form.get("register") or "", form.get("register_file")), projects=[{k: p.get(k) or "" for k in ("name", "place", "detail")} for p in work],
                               catalogue=[{"name": g.get("name") or "", "items": list_items(g.get("items") or "")} for g in form.get("catalogue") or []])
            run_id = cli.run_name(brief)
            run_dir = cli.WORKSPACES / run_id
            run_dir.mkdir(parents=True)
            brief.media_paths = [str(_photo(run_dir / "photos", p["name"], p["data"])) for p in form.get("photos") or []]
            _item_photos(brief, form.get("item_photos") or [], run_dir / "photos" / "items")
            for n, (p, given) in enumerate(zip(brief.projects, work), 1):
                pictures = given.get("photos") or []
                if len(pictures) > 12:
                    raise ValueError(f"{p.name}: twelve photos at most")
                p.photos = [str(_photo(run_dir / "photos" / f"project-{n}", x["name"], x["data"])) for x in pictures]
            if logo := form.get("logo"):
                brief.logo_path = str(_photo(run_dir / "logo", logo["name"], logo["data"]))
        except (ValidationError, ValueError, KeyError, TypeError, AttributeError) as e:
            if run_dir:
                shutil.rmtree(run_dir, ignore_errors=True)
            if isinstance(e, ValidationError):
                first = e.errors()[0]
                raise Refused(400, f"{str(first['loc'][0]).replace('_', ' ') + ': ' if first['loc'] else ''}{first['msg'].removeprefix('Value error, ')}") from e
            if isinstance(e, ValueError) and not isinstance(e, binascii.Error):  # check_image: "<path>: not a PNG/JPEG/... image"
                raise Refused(400, re.sub(r"^.*[\\/](?=[^\\/:]*: )", "", str(e))) from e
            raise Refused(400, "A picture did not arrive in one piece. Please choose it again.") from e
        (run_dir / "brief.json").write_text(brief.model_dump_json(indent=2), encoding="utf-8")
        return brief, run_id

    def show(self, run_id: str) -> dict:
        busy = self._busy() == run_id  # read first: a job that ends in between is seen as busy once more, never as stopped
        _, _, state = self._state(run_id)
        values, run_dir = state.values, cli.WORKSPACES / run_id
        if not values and not busy and run_id not in self.errors:
            raise Refused(404, "There is no saved progress for this site.")
        gate = None if busy else next((i.value for t in state.tasks for i in t.interrupts), None)
        log = [e for e in read_log(run_dir) if "model" not in e]
        seconds = [0.0] * 5
        for e in log:
            seconds[STEP.get(e["stage"], 4)] += e["seconds"]
        since = time.mktime(time.strptime(log[-1]["time"], "%Y-%m-%dT%H:%M:%S")) if log else run_dir.stat().st_ctime
        out = {"id": run_id, "name": values.get("brief", {}).get("company_name") or run_id, "demo": is_demo(run_dir), "busy": busy,
               "error": self.errors.get(run_id), "step": STEP.get(state.next[0], 0) if state.next else (5 if values.get("status") else 0),
               "seconds": [round(s, 1) for s in seconds], "elapsed": max(0, round(time.time() - since)) if busy else None,
               "gate": gate and gate.get("gate", "design"), "status": values.get("status"), "revisions": values.get("revisions", []),
               "version": len(values.get("revisions", [])) + 1}
        if out["gate"] == "design":
            name = f"v{out['version']}"
            out["designs"] = [{"why": o["design"]["rationale"], "fonts": f"{o['design']['style']['typography']['heading']} and {o['design']['style']['typography']['body']}",
                               "page": o["draft"] and self._serve(f"{run_id}/draft-{n}", run_dir / "drafts" / f"{name}-{n}"),
                               "picture": o["draft"] and f"/draft/{run_id}/{name}-{n}.png", "sheet": f"/preview/{run_id}/{out['version']}{('', '-b', '-c')[n]}"}
                              for n, o in enumerate(gate.get("options", []))]
        if values.get("site_dir") and out["step"] >= 4:
            edits, undo = values.get("site_edits", []), values.get("undo", [])
            last = undo[-1]["edit"] if undo else None
            asked = {e["request"] for e in edits if e["result"].startswith("applied")}
            out |= {"site": self._serve(run_id, Path(values["site_dir"]) / "dist"), "edits": edits, "undo": last,
                    "before": None if last is None or busy else self._serve(f"{run_id}/before", run_dir / "before" / str(last)),
                    "working_on": values.get("site_request"), "unchecked": values.get("unchecked", False),
                    "suggestions": [c for c in CHANGES if c not in asked] if is_demo(run_dir) else None,
                    "build_ok": values.get("build_ok"), "build_log": None if values.get("build_ok") else values.get("build_log", "")[-600:],
                    "folder": str(Path(values["site_dir"]).resolve() / "dist"),
                    "audit_passed": values.get("audit_passed"), "audit_issues": values.get("audit_issues", []),
                    "rounds": [{k: r.get(k) for k in ("issue", "result")} for r in values.get("refine_rounds", [])]}
        return out

    def _serve(self, key: str, folder: Path) -> str | None:
        """A built site on a port of its own, so that nothing in it can reach the studio."""
        with self.lock:
            at, server, url = self.sites.get(key, (None, None, None))
            if at != folder:
                if server:
                    server.__exit__(None, None, None)
                    del self.sites[key]
                url = None
                if folder.is_dir():
                    server = serve(folder)
                    url = server.__enter__()
                    self.sites[key] = (folder, server, url)
        return url

    def decide(self, run_id: str, d: dict) -> dict:
        with self.lock:
            graph, cfg, state = self._state(run_id)
            if self._busy():
                raise Refused(409, "Another step is still running. Wait until it is finished.")
            gate = next((i.value for t in state.tasks for i in t.interrupts), None)
            kind, action = gate and gate.get("gate", "design"), d.get("action")
            if action == "continue" and state.next and not gate:  # stopped halfway: closed, or an error
                self._work(run_id, graph, cfg, None)
                return {"id": run_id}
            if action == "reopen" and state.values.get("status") == "done":
                reopen(graph, cfg)
                return {"id": run_id}
            if kind == "design" and d.get("version") != len(state.values.get("revisions", [])) + 1:
                raise Refused(409, "There is a newer design than the one you were looking at. Please look at it first.")
            options = gate.get("options", []) if kind == "design" else []
            choice = {"choice": d.get("choice")} if len(options) > 1 else {}
            if choice and action in ("approve", "edit") and (type(d.get("choice")) is not int or not 0 <= d["choice"] < len(options)):
                raise Refused(400, "Please choose one of the designs first.")
            answer = {("design", "approve"): choice | {"action": "approve"}, ("design", "reject"): {"action": "reject"},
                      ("site", "done"): {"action": "done"}}.get((kind, action))
            if (kind, action) == ("design", "edit"):
                if is_demo(cli.WORKSPACES / run_id):
                    raise Refused(400, "The demo has only this one design: changing it needs the AI model.")
                if not (feedback := str(d.get("feedback") or "").strip()):
                    raise Refused(400, "Please write what should be different.")
                answer = choice | {"action": "edit", "feedback": feedback}
            if kind == "site" and action == "edit":
                if not (request := str(d.get("request") or "").strip()):
                    raise Refused(400, "Please write what should be different.")
                if is_demo(cli.WORKSPACES / run_id) and request not in CHANGES:
                    raise Refused(400, "The demo has answers only for the changes on its list. Others need the AI model.")
                answer = {"action": "edit", "request": request}
            if kind == "site" and action == "undo":
                undo = state.values.get("undo", [])
                if not undo or undo[-1]["edit"] != d.get("edit"):
                    raise Refused(409, "That is no longer the latest change.")
                answer = {"action": "undo"}
            if kind == "site" and action == "check":
                answer = {"action": "check"}
            if answer is None:
                raise Refused(409, "This step is not waiting for that answer.")
            from langgraph.types import Command
            self._work(run_id, graph, cfg, Command(resume=answer))
        return {"id": run_id}

    def save(self, run_id: str) -> dict:
        _, _, state = self._state(run_id)
        if self._busy() == run_id:
            raise Refused(409, "Another step is still running. Wait until it is finished.")
        try:
            folder = export(state.values, run_id, cli.EXPORTS).resolve()
        except ValueError as e:
            raise Refused(409, f"Not saved: {e}.") from e
        webbrowser.open(folder.as_uri())  # the studio runs on the owner's own computer
        return {"folder": str(folder)}

    def setup(self) -> dict:
        """What is missing on this computer: for the demo, and for a site of one's own."""
        from sitetailor.doctor import check
        demo, ai, _ = check(self.config)
        return {k: [{"name": n, "problem": p, "fix": f} for n, p, f in found if p] for k, found in (("demo", demo), ("own", ai))}

    def _card(self, run_id: str) -> dict:
        """The business name and the newest draft picture of one earlier site."""
        try:
            name = self._state(run_id)[2].values.get("brief", {}).get("company_name")
        except Exception:  # noqa: BLE001 (one damaged site must not empty the whole list)
            name = None
        drafts = [f for f in (cli.WORKSPACES / run_id / "drafts").glob("*.png") if re.fullmatch(r"v\d+-\d", f.stem)]
        newest = max(drafts, key=lambda f: f.stat().st_mtime, default=None)
        return {"name": name or run_id, "picture": newest and f"/draft/{run_id}/{newest.name}"}

    def home(self) -> dict:
        runs = [{"id": r, "when": w, "status": s, **self._card(r)} for r, w, s in list_runs(cli.WORKSPACES) if s != "no log"][:12]  # those are benchmark folders
        return {"runs": runs, "busy": self._busy(), "languages": {c: f"{lang.native} ({lang.name})" if c != "en" else lang.name for c, lang in LANGUAGES.items()}}

class Handler(BaseHTTPRequestHandler):
    studio: Studio
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *a):
        pass

    def _send(self, status: int, body: bytes, kind: str, csp: str = "default-src 'none'") -> None:
        self.send_response(status)
        for k, v in {"Content-Type": f"{kind}; charset=utf-8", "Content-Length": str(len(body)), "Cache-Control": "no-store",
                     "Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _answer(self, work) -> None:
        self.taken = False  # the body of this request was read
        try:
            # another website that points its own address at this computer still sends its own name
            if self.headers.get("Host") not in self._hosts():
                raise Refused(403, "The studio only answers on this computer.")
            status, out = 200, work()
        except Refused as e:
            self._discard()
            status, out = e.status, {"error": str(e)}
        except Exception as e:  # noqa: BLE001 (a fault in the studio must not leave the page waiting)
            self.close_connection = True
            status, out = 500, {"error": f"The studio made a mistake: {type(e).__name__}: {e}"[:600]}
        if out is not None:
            self._send(status, json.dumps(out, ensure_ascii=False).encode(), "application/json")

    def _discard(self) -> None:
        """Read what is left of a refused request: hanging up while the page still sends makes Windows drop the answer too."""
        self.close_connection = True
        size = self.headers.get("Content-Length") or ""
        left = 0 if self.taken or not size.isdecimal() else min(int(size), 4 * MAX_BODY)
        try:
            self.connection.settimeout(5)
            while left > 0 and (part := self.rfile.read(min(left, 2**16))):
                left -= len(part)
        except OSError:
            pass  # the page gave up first

    def _hosts(self) -> list[str]:
        port = self.server.server_address[1]
        return [f"127.0.0.1:{port}", f"localhost:{port}"]

    def do_GET(self):
        def work():
            path = self.path.split("?")[0]
            if path in FILES:
                name, kind = FILES[path]
                return self._send(200, (HERE / name).read_bytes(), kind, PAGE_CSP)
            if path in ("/api/home", "/api/setup"):
                return getattr(self.studio, path[5:])()
            if m := re.fullmatch(r"/api/runs/([\w-]+)", path):
                return self.studio.show(m[1])
            if (m := re.fullmatch(r"/preview/([\w-]+)/(\d+(?:-[bc])?)", path)) and (f := cli.WORKSPACES / m[1] / f"preview-v{m[2]}.html").is_file():
                return self._send(200, f.read_bytes(), "text/html", PREVIEW_CSP)
            if (m := re.fullmatch(r"/draft/([\w-]+)/(v\d+-\d)\.png", path)) and (f := cli.WORKSPACES / m[1] / "drafts" / f"{m[2]}.png").is_file():
                return self._send(200, f.read_bytes(), "image/png")
            raise Refused(404, "Not found.")
        self._answer(work)

    def do_POST(self):
        def work():
            # only the studio's own page: other pages in the browser can send requests here too
            if self.headers.get("Origin") != f"http://{self.headers.get('Host')}" or self.headers.get_content_type() != "application/json":
                raise Refused(403, "Only the studio's own page can do this.")
            size = self.headers.get("Content-Length") or ""
            if not size.isdecimal() or int(size) > MAX_BODY:
                raise Refused(413, "The pictures are too large together. Use fewer, or smaller ones.")
            try:
                self.taken = True
                data = json.loads(self.rfile.read(int(size)))
            except ValueError:
                data = None
            if not isinstance(data, dict):
                raise Refused(400, "The answer could not be read.")
            if self.path == "/api/runs":
                return self.studio.create(data)
            if m := re.fullmatch(r"/api/runs/([\w-]+)/decision", self.path):
                return self.studio.decide(m[1], data)
            if m := re.fullmatch(r"/api/runs/([\w-]+)/export", self.path):
                return self.studio.save(m[1])
            raise Refused(404, "Not found.")
        self._answer(work)


def start(config: str, port: int) -> _Server:
    return _Server(("127.0.0.1", port), type("StudioHandler", (Handler,), {"studio": Studio(config)}))


def studio(config: str, port: int, open_page: bool = True) -> None:
    try:
        httpd = start(config, port)
    except OSError as e:
        raise SystemExit(f"The studio could not open on port {port} ({e.strerror}). Is it open already? Another port: sitetailor studio --port {port + 1}") from e
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"The studio is open at {url}\nOnly this computer can reach it. Ctrl+C closes it; sites in progress are kept.")
    if open_page:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("Studio closed.")
