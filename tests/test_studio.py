"""The studio: the terminal's run on a local page. The slow parts (npm build, audits) are replaced here; the approval gate,
the saved answers of the demo and the saved progress are the real ones."""
import base64
import http.client
import json
import threading
import time
from pathlib import Path
from urllib.request import urlopen

import pytest
from playwright.sync_api import sync_playwright

from sitetailor import cli
from sitetailor.demo import CHANGES, SavedAnswers
from sitetailor.graph.nodes import assembler, design_director
from sitetailor.llm.vram_manager import VramManager, load_models
from sitetailor.studio.server import start
from sitetailor.tools import browser, scanners

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 40).decode()
FORM = {"company_name": "Asha Tailors", "business_summary": "Tailor for blouses and alterations.", "location": "Surat", "theme": "calm"}


CUT = []  # what the next build dies of


def _build(site_dir):
    if CUT:
        raise OSError(CUT.pop())
    (site_dir / "dist").mkdir(exist_ok=True)
    dark = "#about {" in (site_dir / "src/styles/looks.css").read_text(encoding="utf-8")
    first = "contact" if (page := (site_dir / "src/pages/index.astro").read_text(encoding="utf-8")).index("<Contact") < page.index("<Services") else "services"
    (site_dir / "dist/index.html").write_text(f"<!doctype html><title>Built</title><h1>{'Dark' if dark else 'Light'}, {first} first</h1>", encoding="utf-8")
    return True, ""


@pytest.fixture
def studio(monkeypatch, tmp_path):
    real = cli._stages
    monkeypatch.setattr(cli, "WORKSPACES", tmp_path / "ws")
    monkeypatch.setattr(cli, "EXPORTS", tmp_path / "exports")
    monkeypatch.setattr(cli, "_stages", lambda *a: (*real(*a)[:3], None, None))
    monkeypatch.setattr(assembler, "build_site", _build)
    httpd = start("config/models.yaml", 0)
    monkeypatch.setattr(httpd.RequestHandlerClass.studio, "setup", lambda: {"demo": [], "own": []})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def call(httpd, method, path, body=None, **headers):
    port = httpd.server_address[1]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    given = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"} if body is not None else {}
    c.request(method, path, None if body is None else json.dumps(body), {k: v for k, v in (given | headers).items() if v})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, json.loads(data) if r.headers.get_content_type() == "application/json" else data.decode()


def settled(httpd, run_id):
    for _ in range(1200):  # about a minute: GitHub's Windows computers are sometimes slow
        status, run = call(httpd, "GET", f"/api/runs/{run_id}")
        if status != 200 or not run["busy"]:
            return run
        time.sleep(0.05)
    raise AssertionError("still busy")


def test_the_demo_waits_for_a_person_and_carries_on_after_a_restart(studio):
    run_id = call(studio, "POST", "/api/runs", {"demo": True})[1]["id"]
    run = settled(studio, run_id)
    assert (run["gate"], run["step"], run["name"], "site" in run) == ("design", 1, "Kesar Bakehouse", False)
    assert all("Design proposal" in call(studio, "GET", d["sheet"])[1] and "Light" in urlopen(d["page"], timeout=20).read().decode() for d in run["designs"])
    assert len(run["designs"]) == 3 and urlopen(f"http://127.0.0.1:{studio.server_address[1]}{run['designs'][2]['picture']}", timeout=20).read(4) == b"\x89PNG"
    decide = lambda **d: call(studio, "POST", f"/api/runs/{run_id}/decision", d)
    assert decide(action="approve")[0] == 409 and decide(action="approve", version=2)[0] == 409  # only the design that was seen
    assert decide(action="done")[0] == 409 and decide(action="continue")[0] == 409  # no way around the gate
    assert "needs the AI model" in decide(action="edit", version=1, choice=1, feedback="blue")[1]["error"]
    assert not (cli.WORKSPACES / run_id / "site").exists()
    assert all("choose one" in decide(action="approve", version=1, **c)[1]["error"] for c in ({}, {"choice": 3}, {"choice": "1"}, {"choice": True}))
    assert "no finished site" in call(studio, "POST", f"/api/runs/{run_id}/export", {})[1]["error"]
    s = studio.RequestHandlerClass.studio
    s.graphs.clear()  # as after closing and opening the studio
    assert decide(action="approve", version=1, choice=2)[0] == 200
    run = settled(studio, run_id)
    chosen = json.loads((cli.WORKSPACES / run_id / "design.approved.json").read_text(encoding="utf-8"))
    assert chosen == json.loads((cli.WORKSPACES / run_id / "design-v1-c.json").read_text(encoding="utf-8")) and chosen["sections"][0]["kind"] == "hero-split"
    assert (run["gate"], run["step"], run["build_ok"]) == ("site", 4, True) and run["site"].startswith("http://127.0.0.1:")
    page = lambda url: urlopen(url, timeout=20).read().decode()
    assert "only for the changes on its list" in decide(action="edit", request="Make it purple")[1]["error"]
    assert decide(action="undo", edit=0)[0] == 409  # nothing to take back yet
    for n, change in enumerate(CHANGES[:2]):
        assert decide(action="edit", request=change)[0] == 200
        run = settled(studio, run_id)
        assert run["edits"][n]["result"].startswith("applied") and run["undo"] == n and run["unchecked"] and change not in run["suggestions"]
    assert "Dark, contact" in page(run["site"]) and "Light, contact" in page(run["before"])
    assert decide(action="undo", edit=0)[0] == 409  # a page left open: the latest change is another one
    assert decide(action="undo", edit=1)[0] == 200
    run = settled(studio, run_id)
    assert run["edits"][1]["result"].startswith("undone") and run["undo"] == 0 and CHANGES[1] in run["suggestions"]
    assert "Light, contact" in page(run["site"]) and "Light, services" in page(run["before"])
    assert decide(action="done")[0] == 200 and settled(studio, run_id)["status"] == "done"
    assert call(studio, "GET", "/api/home")[1]["runs"][0]["status"] == "done"
    assert decide(action="reopen")[0] == 200 and decide(action="reopen")[0] == 409  # only a finished one
    run = settled(studio, run_id)
    assert (run["gate"], run["status"], run["step"]) == ("site", None, 4) and len(run["edits"]) == 2
    assert decide(action="edit", request=CHANGES[1])[0] == 200 and settled(studio, run_id)["edits"][2]["result"].startswith("applied")


def test_only_its_own_page_can_give_orders(studio):
    port = studio.server_address[1]
    for headers in ({"Origin": "https://evil.example"}, {"Origin": None}, {"Content-Type": "text/plain"}, {"Host": "evil.example"},
                    {"Host": f"evil.example:{port}", "Origin": f"http://evil.example:{port}"}):
        assert call(studio, "POST", "/api/runs", {"demo": True}, **headers)[0] == 403, headers
    assert call(studio, "GET", "/api/home", Host="evil.example")[0] == 403
    for _ in range(5):  # refused while it still sends: the answer arrives, not a dropped connection
        assert call(studio, "POST", "/api/runs", {"x": "x" * 8_000_000}, Origin=None)[0] == 403
    for path in ("/api/runs/..", "/preview/../1", "/server.py", "/../server.py", "/api/runs/nothing"):
        assert call(studio, "GET", path)[0] == 404, path
    assert not cli.WORKSPACES.exists() and studio.server_address[0] == "127.0.0.1"


def test_a_form_becomes_a_brief_and_file_paths_are_ignored(studio, monkeypatch):
    monkeypatch.setattr(cli, "_graph", lambda run_dir, config: (type("G", (), {
        "get_state": lambda *a: type("S", (), {"values": {}, "tasks": [], "next": ()})(), "invoke": lambda *a: None})(), None))
    post = lambda **more: call(studio, "POST", "/api/runs", FORM | more)
    assert post(location=" ")[1]["error"] == "Please fill in where it is."
    assert "at least two" in post(services=[{"name": "Blouses"}])[1]["error"]
    assert post(photos=[{"name": "x.png", "data": base64.b64encode(b"<html>").decode()}])[1]["error"] == "x.png: not a PNG/JPEG/WebP/AVIF image"
    assert "one piece" in post(photos=[{"name": "x.png", "data": "abc"}])[1]["error"]
    assert not list(cli.WORKSPACES.iterdir())  # nothing is left of refused forms
    status, out = post(media_paths=["C:/Windows/win.ini"], logo_path="C:/Windows/win.ini", about="", services=[],
                       photos=[{"name": "..\\..\\bridal blouse.png", "data": PNG}, {"name": "bridal blouse.PNG", "data": PNG}])
    assert status == 200, out
    brief = json.loads((cli.WORKSPACES / out["id"] / "brief.json").read_text(encoding="utf-8"))
    folder = (cli.WORKSPACES / out["id"] / "photos").resolve()
    assert brief["media_paths"] == [str(folder / "bridal-blouse.png"), str(folder / "bridal-blouse-2.png")]
    assert brief["logo_path"] is None and brief["about"] is None
    # projects: their pictures are stored per project; a path from the page is dropped, a nameless project refused
    assert "projects" in post(projects=[{"detail": "No name"}])[1]["error"]
    status, out = post(company_name="Stone Works", projects=[{"name": "Old gate", "photos": [{"name": "a.png", "data": PNG}]}, {"name": "Well", "photos": [{"name": "a.png", "data": PNG}]}])
    assert status == 200, out
    projects = json.loads((cli.WORKSPACES / out["id"] / "brief.json").read_text(encoding="utf-8"))["projects"]
    assert [Path(p["photos"][0]).parent.name for p in projects] == ["project-1", "project-2"]
    # the list: lines become items, prices stay as written, a photo finds its item by name or is refused by name
    menu = [{"name": "Cakes", "items": "Cake | ₹300\nChocolate cake | ₹1,450 a kg | Dark, not sweet\n\nPlum tart\ton request"}]
    status, out = post(company_name="Bakery", catalogue_kind="menu", catalogue=menu, item_photos=[{"name": "chocolate-cake 2.png", "data": PNG}])
    assert status == 200, out
    items = json.loads((cli.WORKSPACES / out["id"] / "brief.json").read_text(encoding="utf-8"))["catalogue"][0]["items"]
    assert [(i["name"], i["price"], i["detail"], bool(i["photo"])) for i in items] == [
        ("Cake", "₹300", "", False), ("Chocolate cake", "₹1,450 a kg", "Dark, not sweet", True), ("Plum tart", "on request", "", False)]
    assert "bread.png" in post(company_name="Bad", catalogue=menu, item_photos=[{"name": "bread.png", "data": PNG}])[1]["error"]
    assert "catalogue" in post(company_name="Bad", catalogue=[{"name": "Empty", "items": " "}])[1]["error"]
    # the enquiry form: an unclear number is refused, never guessed
    status, out = post(company_name="Form Bakery", enquiry_email="hello@example.com", enquiry_whatsapp="+91 98765 43210", enquiry_questions=["For which date?"])
    assert status == 200, out
    saved = json.loads((cli.WORKSPACES / out["id"] / "brief.json").read_text(encoding="utf-8"))
    assert (saved["enquiry_email"], saved["enquiry_whatsapp"], saved["enquiry_questions"]) == ("hello@example.com", "+919876543210", ["For which date?"])
    assert "country code" in post(company_name="Bad", enquiry_whatsapp="98765 43210")[1]["error"]
    # the list of all work: pasted or from a file in any of Excel's encodings; an Excel file itself is refused with the way out
    b64 = lambda data: base64.b64encode(data).decode()
    work = "Name;Place\nCaf\u00e9 roof;Surat\n"
    for n, given in enumerate(({"register": work.replace(";", "\t")}, *({"register_file": {"name": "w.csv", "data": b64(work.encode(c))}} for c in ("utf-8-sig", "utf-16", "cp1252")))):
        status, out = post(company_name=f"Mason {n}", **given)
        assert status == 200, out
        saved = json.loads((cli.WORKSPACES / out["id"] / "brief.json").read_text(encoding="utf-8"))["register_of_work"]
        assert saved == {"columns": ["Name", "Place"], "rows": [["Caf\u00e9 roof", "Surat"]]}
    assert "copy the rows" in post(company_name="Bad", register_file={"name": "w.xlsx", "data": b64(b"PK\x03\x04\0\0")})[1]["error"]
    assert "not both" in post(company_name="Bad", register=work, register_file={"name": "w.csv", "data": b64(work.encode())})[1]["error"]
    assert "headings" in post(company_name="Bad", register="Only a title")[1]["error"]
    assert post(company_name="Bad", projects=[{"name": "Old gate", "photos": ["C:/Windows/win.ini"]}])[0] == 400


def test_a_failed_step_is_shown_and_can_be_tried_again(studio, monkeypatch):
    real = design_director.propose
    monkeypatch.setattr(design_director, "propose", lambda *a, **k: 1 / 0)
    run_id = call(studio, "POST", "/api/runs", {"demo": True})[1]["id"]
    run = settled(studio, run_id)
    assert "division by zero" in run["error"] and run["step"] == 0 and run["gate"] is None
    monkeypatch.setattr(design_director, "propose", real)
    studio.RequestHandlerClass.studio.graphs.clear()
    assert call(studio, "POST", f"/api/runs/{run_id}/decision", {"action": "continue"})[0] == 200
    run = settled(studio, run_id)
    assert run["gate"] == "design" and run["error"] is None


def test_a_failed_build_is_not_called_built(studio, monkeypatch):
    # the studio checks sites after the build in real life: that step must not run, nor say that all is well
    real, stages = assembler.build_site, cli._stages
    monkeypatch.setattr(cli, "_stages", lambda *a: (*stages(*a)[:3], lambda *_, **__: 1 / 0, None))
    run_id = call(studio, "POST", "/api/runs", {"demo": True})[1]["id"]
    settled(studio, run_id)
    studio.RequestHandlerClass.studio.graphs.clear()
    monkeypatch.setattr(assembler, "build_site", lambda site: (False, "npm error network"))
    call(studio, "POST", f"/api/runs/{run_id}/decision", {"action": "approve", "version": 1, "choice": 0})
    run = settled(studio, run_id)
    assert (run["gate"], run["build_ok"], run["error"]) == ("site", False, None) and "network" in run["build_log"]
    with sync_playwright() as p:
        b = browser.launch(p)
        page = b.new_page()
        page.goto(f"http://127.0.0.1:{studio.server_address[1]}/#{run_id}")
        page.wait_for_selector("#panel h2:text-is('The site could not be built')")
        assert page.locator("#panel button").all_inner_texts() == ["Try again"]
        b.close()
    monkeypatch.setattr(cli, "_stages", stages)
    monkeypatch.setattr(assembler, "build_site", real)
    studio.RequestHandlerClass.studio.graphs.clear()
    assert call(studio, "POST", f"/api/runs/{run_id}/decision", {"action": "check"})[0] == 200
    assert settled(studio, run_id)["build_ok"]


def test_from_form_to_site_with_the_keyboard_alone(studio, monkeypatch):
    # the demo's saved design for a form that was typed in, so that changing and approving can both be tried
    monkeypatch.setattr(cli, "_vram", lambda config, run_dir=None: VramManager(SavedAnswers(), load_models(config), run_dir))
    url, faults = f"http://127.0.0.1:{studio.server_address[1]}/", []
    with sync_playwright() as p:
        b = browser.launch(p)

        def look(address):  # the accessibility check, on a computer and on a phone
            for size in ((1280, 900), (375, 800)):
                page = b.new_page(viewport={"width": size[0], "height": size[1]}, bypass_csp=True)  # axe is put into the page
                page.goto(address)
                page.wait_for_function("document.querySelector('#languages input') || document.querySelector('#panel h2')")
                assert scanners.axe(page) == [], (address, size)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (address, size)
                page.close()

        look(url)
        page = b.new_page()
        page.on("console", lambda m: m.type == "error" and faults.append(f"{m.text} {m.location['url']}"))
        page.on("pageerror", lambda e: faults.append(str(e)))
        page.goto(url)
        page.wait_for_selector("#languages input")

        def go(selector, press=None, text=None):
            for _ in range(60):
                if page.evaluate("s => document.activeElement.matches(s)", selector):
                    break
                page.keyboard.press("Tab")
            else:
                raise AssertionError(f"{selector} cannot be reached with Tab")
            if text:
                page.keyboard.type(text)
            if press:
                page.keyboard.press(press)

        go("#start", "Enter")
        assert page.evaluate("document.activeElement.name") == "company_name"  # taken to the first empty field
        go("[name=company_name]", text="Kesar Bakehouse")
        go("[name=location]", text="Navrangpura, Ahmedabad")
        go("[name=business_summary]", text="Family-run bakery making eggless cakes, nankhatai, khari and fresh sourdough.")
        go("#start", "Enter")
        page.wait_for_selector("#panel textarea")
        look(page.url)
        go("#designs button:nth-child(2)", "Enter")
        page.wait_for_selector("#panel button:text-is('Approve design B')")
        assert page.inner_text("#frame-title") == "Design B" and page.locator("#designs img").count() == 3
        go("#panel textarea", text="Darker, please")
        page.wait_for_timeout(5500)  # the page asks again in between: the words must stay
        assert page.input_value("#panel textarea") == "Darker, please"
        go("#panel button.quiet", "Enter")
        page.wait_for_selector("#frame-title:text-is('Design 2')")
        assert page.is_hidden("#designs")  # the chosen one was changed
        page.wait_for_selector("#panel button")
        go("#panel button", "Enter")
        page.wait_for_selector("#panel h2:text-is('Your site is built')")
        assert page.frame_locator("#frame").locator("h1").inner_text() == "Light, services first"
        CUT.append("the disk is full")
        go("#panel textarea", text=CHANGES[1])  # one the saved answers know
        go("#panel button", "Enter")
        page.wait_for_selector("#panel h2:text-is('This step did not work')", timeout=10000)
        assert "the disk is full" in page.inner_text("#run-error") and "Working on it" not in page.inner_text("#panel")
        go("#panel button", "Enter")  # Try again
        page.wait_for_selector(".changes button")
        seen = page.frame_locator("#frame").locator("h1")
        assert seen.inner_text() == "Dark, services first" and page.inner_text("#live").startswith("Done: ")
        look(page.url)
        go("#frame-tools button", "Enter")
        page.frame_locator("#frame").locator("h1:text-is('Light, services first')").wait_for()
        go(".changes button", "Enter")
        page.wait_for_selector(".changes .undone")
        page.frame_locator("#frame").locator("h1:text-is('Light, services first')").wait_for()
        page.locator("#frame-tools [aria-label='Last change']").wait_for(state="detached")  # nothing left to compare
        opened = []
        monkeypatch.setattr("webbrowser.open", opened.append)
        page.locator("#panel button:text-is('Save as a folder')").focus()
        page.keyboard.press("Enter")
        saved = page.locator("#panel code").inner_text()
        assert "Light, services first" in Path(saved, "site/index.html").read_text(encoding="utf-8") and opened == [Path(saved).as_uri()]
        assert page.locator("#panel ol a").evaluate_all("a => a.map(x => new URL(x.href).protocol + x.rel)") == ["https:noopener noreferrer"] * 2
        look(page.url)
        page.locator("#panel button:text-is('Finish')").focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#panel h2:text-is('Finished')")
        page.locator("#panel button:text-is('Open it again to change it')").focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#panel button:text-is('Finish')")
        b.close()
    assert faults == []


def test_design_approval_fits_laptop(studio):
    run_id = call(studio, "POST", "/api/runs", {"demo": True})[1]["id"]
    assert settled(studio, run_id)["gate"] == "design"
    with sync_playwright() as p:
        b = browser.launch(p)
        for width, height in ((375, 800), (1366, 768), (1440, 900)):
            page = b.new_page(viewport={"width": width, "height": height})
            page.goto(f"http://127.0.0.1:{studio.server_address[1]}/#{run_id}")
            approve = page.locator("#panel button").first
            approve.wait_for()
            page.evaluate("document.fonts.ready")
            assert approve.inner_text().startswith("Approve")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if width > 860:
                box = approve.bounding_box()
                assert box and box["y"] + box["height"] <= height
            page.close()
        b.close()


@pytest.mark.parametrize("size", [(1280, 900), (375, 800)])
def test_studio_follows_system_colour_scheme_without_recolouring_site(studio, size):
    url = f"http://127.0.0.1:{studio.server_address[1]}/"
    run_id = call(studio, "POST", "/api/runs", {"demo": True})[1]["id"]
    assert settled(studio, run_id)["gate"] == "design"
    with sync_playwright() as p:
        b = browser.launch(p)
        page = b.new_page(viewport={"width": size[0], "height": size[1]}, color_scheme="light", bypass_csp=True)

        def check_modes():
            background = {}
            for mode in ("light", "dark"):
                page.emulate_media(color_scheme=mode)
                assert page.evaluate("mode => matchMedia(`(prefers-color-scheme: ${mode})`).matches", mode)
                background[mode] = page.locator("body").evaluate("el => getComputedStyle(el).backgroundColor")
                assert scanners.axe(page) == [], (size, mode)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (size, mode)
            assert background["light"] != background["dark"]
            page.emulate_media(color_scheme="light")
            assert page.locator("body").evaluate("el => getComputedStyle(el).backgroundColor") == background["light"]

        page.goto(url)
        page.wait_for_selector("#languages input")
        check_modes()
        page.goto(url + "#" + run_id)
        page.wait_for_selector("#panel button:text-is('Approve design A')")
        check_modes()
        page.locator("#panel button:text-is('Approve design A')").click()
        page.wait_for_selector("#panel h2:text-is('Your site is built')")
        frame = page.frame_locator("#frame")
        assert frame.locator("h1").inner_text() == "Light, services first"
        site_style = "el => [getComputedStyle(el).backgroundColor, getComputedStyle(el).color]"
        original = frame.locator("body").evaluate(site_style)
        check_modes()
        page.emulate_media(color_scheme="dark")
        assert frame.locator("h1").inner_text() == "Light, services first"
        assert frame.locator("body").evaluate(site_style) == original
        assert frame.locator("body").evaluate("el => el.ownerDocument.defaultView.matchMedia('(prefers-color-scheme: dark)').matches")
        b.close()
