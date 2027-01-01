"use strict";
const $ = (s, at = document) => at.querySelector(s);
const STEPS = [
  ["Design", "The model writes the page and proposes three looks for it"],
  ["Your approval", "Your site is made only after this"],
  ["Build", "The pages are put together from the approved design"],
  ["Checks", "Accessibility, speed, links, security; problems are repaired"],
  ["Your site", "Look at it, change it, finish"],
];
const LETTERS = "ABC";
const TITLE = document.title;
let timer, shown = {};

// text only, never HTML: names and messages come from the model or from the owner
function el(tag, props = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) k in e ? (e[k] = v) : e.setAttribute(k, v);
  e.append(...children);
  return e;
}

async function api(path, body) {
  let r;
  try {
    r = await fetch("/api/" + path, body && { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch {
    throw Object.assign(new Error("The studio is not answering. Is it still open in the terminal?"), { offline: true });
  }
  const data = await r.json();
  if (!r.ok) throw new Error(data.error);
  return data;
}

/* ---------- start page ---------- */
function serviceRow() {
  const n = $("#services").children.length + 1;
  $("#services").append(el("div", { className: "service" },
    el("label", {}, `Service ${n}`, el("input", { className: "s-name" })),
    el("label", {}, `One sentence about service ${n}`, el("input", { className: "s-detail" }))));
  $("#add-service").hidden = n >= 6;
}

function groupRow() {
  const n = $("#groups").children.length + 1;
  $("#groups").append(el("div", { className: "group" },
    el("label", {}, `Group ${n}`, el("input", { className: "g-name", maxLength: 80, placeholder: "Cakes" })),
    el("label", {}, `Items of group ${n} `, el("span", { className: "hint" }, "One on each line: name | price | a few words. Or paste three columns from a spreadsheet."),
      el("textarea", { className: "g-items", rows: 5, placeholder: "Chocolate cake | ₹450 | With dark chocolate" }))));
  $("#add-group").textContent = "Add another group";
  $("#add-group").hidden = n >= 12;
  $("#item-photos-label").hidden = false;
}

function projectRow() {
  const n = $("#projects").children.length + 1;
  $("#projects").append(el("div", { className: "project" },
    el("label", {}, `Project ${n}`, el("input", { className: "p-name", maxLength: 80 })),
    el("label", {}, "Where and when", el("input", { className: "p-place", maxLength: 80, placeholder: "Siddhpur, 2019" })),
    el("label", { className: "wide" }, "What you did there", el("textarea", { className: "p-detail", rows: 3, maxLength: 1000 })),
    el("label", { className: "wide" }, "Its photos ", el("span", { className: "hint" }, "Up to twelve. The first one is shown large."),
      el("input", { type: "file", className: "p-photos", multiple: true, accept: ".jpg,.jpeg,.png,.webp,.avif" }))));
  $("#add-project").hidden = n >= 12;
}

const DRAFT_KEY = "sitetailor.brief.draft";
const brief = $("#brief");
const draftFields = () => [...brief.querySelectorAll("input[name]:not([type=file]):not([type=radio]), textarea[name], select[name]")];
const draftRows = [
  ["services", serviceRow, 6, [".s-name", ".s-detail"]],
  ["groups", groupRow, 12, [".g-name", ".g-items"]],
  ["projects", projectRow, 12, [".p-name", ".p-place", ".p-detail"]],
];

function saveDraft() {
  const fields = Object.fromEntries(draftFields().map((field) => [
    field.name, field.type === "checkbox" ? field.checked : field.value,
  ]));
  const rows = Object.fromEntries(draftRows.map(([id, , , selectors]) => [
    id, [...$("#" + id).children].map((row) => selectors.map((selector) => $(selector, row).value)),
  ]));
  try { localStorage.setItem(DRAFT_KEY, JSON.stringify({ fields, rows })); } catch { /* Saving is optional. */ }
}

function restoreDraft() {
  let draft;
  try { draft = JSON.parse(localStorage.getItem(DRAFT_KEY)); } catch { return; }
  if (!draft?.fields || !draft?.rows) return;
  for (const field of draftFields()) {
    const value = draft.fields[field.name];
    if (field.type === "checkbox" && typeof value === "boolean") field.checked = value;
    else if (typeof value === "string") field.value = value;
  }
  for (const [id, add, limit, selectors] of draftRows) {
    const values = draft.rows[id];
    if (!Array.isArray(values)) continue;
    const container = $("#" + id);
    for (const row of values.slice(0, limit).keys()) {
      if (!container.children[row]) add();
      if (!Array.isArray(values[row])) continue;
      selectors.forEach((selector, column) => {
        if (typeof values[row][column] === "string") $(selector, container.children[row]).value = values[row][column];
      });
    }
  }
}

function clearDraft() {
  try { localStorage.removeItem(DRAFT_KEY); } catch { /* The form still resets. */ }
  brief.reset();
  for (const [id] of draftRows) $("#" + id).replaceChildren();
  serviceRow();
  serviceRow();
  $("#add-group").textContent = "Add items";
  $("#add-group").hidden = false;
  $("#add-project").hidden = false;
  $("#item-photos-label").hidden = true;
  $("#photos").onchange();
  $("#form-error").textContent = "";
  for (const field of brief.querySelectorAll("[aria-invalid]")) field.removeAttribute("aria-invalid");
}

async function home() {
  $("#home").hidden = false;
  $("#run").hidden = true;
  document.title = TITLE;
  let h;
  try { h = await api("home"); } catch (e) { return void ($("#home-error").textContent = e.message); }
  $("#home-error").textContent = "";
  if (!$("#languages input"))
    for (const [code, name] of Object.entries(h.languages))
      $("#languages").append(el("label", { className: "check" }, el("input", { type: "checkbox", value: code, checked: code === "en" }), name));
  $("#recent").hidden = !h.runs.length;
  $("#recent ul").replaceChildren(...h.runs.map((r) =>
    el("li", {}, el("a", { href: "#" + r.id }, r.id), el("span", { className: "hint" }, r.id === h.busy ? "working now" : r.status))));
  const s = await api("setup").catch(() => null);
  if (!s) return;
  const box = (title, list) => list.length ? [el("div", {}, el("p", {}, el("b", {}, title)),
    el("ul", {}, ...list.map((x) => el("li", {}, `${x.name}: ${x.problem}. `, el("code", {}, x.fix)))))] : [];
  $("#setup").replaceChildren(...box("Missing on this computer:", s.demo), ...box("For a site of your own you still need this. The demo works without it:", s.own));
}

const read = (file) => new Promise((ok, no) => {
  const r = new FileReader();
  r.onload = () => ok({ name: file.name, data: r.result.split(",")[1] ?? "" });
  r.onerror = () => no(new Error(`${file.name} could not be read.`));
  r.readAsDataURL(file);
});

$("#photos").onchange = () => {
  const box = $("#top-photo .thumbs");
  box.querySelectorAll("img").forEach((i) => URL.revokeObjectURL(i.src));
  box.replaceChildren(...[...$("#photos").files].map((f, n) =>
    el("label", {}, el("img", { src: URL.createObjectURL(f), alt: "" }), el("input", { type: "radio", name: "top", value: String(n), checked: !n }), " " + f.name)));
  $("#top-photo").hidden = $("#photos").files.length < 2;
};

async function begin(button, error, form, onStarted) {
  error.textContent = "";
  button.disabled = true;
  try {
    const run = await api("runs", await form());
    onStarted?.();
    location.hash = run.id;
  } catch (e) {
    error.textContent = e.message;
  }
  button.disabled = false;
}
$("#own").onclick = (e) => { e.preventDefault(); $("#brief").scrollIntoView(); $("#brief input").focus({ preventScroll: true }); }; // the address holds the open site
$("#demo").onclick = () => begin($("#demo"), $("#home-error"), () => ({ demo: true }));
$("#add-service").onclick = () => { serviceRow(); $("#services").lastChild.querySelector("input").focus(); };

$("#add-group").onclick = () => { groupRow(); $("#groups").lastChild.querySelector("input").focus(); };
$("#add-project").onclick = () => { projectRow(); $("#projects").lastChild.querySelector("input").focus(); };

brief.addEventListener("input", saveDraft);
$("#clear-brief").onclick = clearDraft;

brief.onsubmit = (ev) => {
  ev.preventDefault();
  const f = ev.target, empty = [...f.querySelectorAll("[required]")].filter((i) => {
    const bad = !i.value.trim();
    i.setAttribute("aria-invalid", bad);
    return bad;
  });
  if (empty.length) {
    $("#form-error").textContent = "Please fill in the marked fields.";
    return empty[0].focus();
  }
  begin($("#start"), $("#form-error"), async () => {
    const text = (n) => f.elements[n].value.trim();
    const photos = [...$("#photos").files], top = Number($("#top-photo input:checked")?.value ?? 0);
    if (photos.length) photos.unshift(...photos.splice(top, 1));
    return {
      ...Object.fromEntries(["company_name", "location", "business_summary", "theme", "about", "contact_details", "enquiry_email", "enquiry_whatsapp", "action_label", "action_url"].map((n) => [n, text(n)])),
      bold_colour: f.elements.bold_colour.checked,
      testimonials: text("testimonials").split("\n").map((t) => t.trim()).filter(Boolean),
      services: [...document.querySelectorAll(".service")].map((s) => ({ name: $(".s-name", s).value.trim(), detail: $(".s-detail", s).value.trim() })).filter((s) => s.name || s.detail),
      enquiry_questions: text("enquiry_questions").split("\n").filter((q) => q.trim()),
      catalogue_kind: f.elements.catalogue_kind.value,
      catalogue: [...document.querySelectorAll(".group")].map((g) => ({ name: $(".g-name", g).value.trim(), items: $(".g-items", g).value })).filter((g) => g.name || g.items.trim()),
      item_photos: await Promise.all([...$("#item-photos").files].map(read)),
      register: f.elements.register.value,
      register_file: $("#register-file").files[0] ? await read($("#register-file").files[0]) : null,
      projects: (await Promise.all([...document.querySelectorAll(".project")].map(async (p) => ({ name: $(".p-name", p).value.trim(), place: $(".p-place", p).value.trim(),
        detail: $(".p-detail", p).value.trim(), photos: await Promise.all([...$(".p-photos", p).files].map(read)) })))).filter((p) => p.name || p.place || p.detail || p.photos.length),
      languages: [...document.querySelectorAll("#languages input:checked")].map((i) => i.value),
      photos: await Promise.all(photos.map(read)),
      logo: $("#logo").files[0] ? await read($("#logo").files[0]) : null,
    };
  }, clearDraft);
};

/* ---------- one site ---------- */
const time = (s) => (s < 60 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);

async function save(r) {
  $("#run-error").textContent = "";
  try {
    shown.saved = (await api(`runs/${r.id}/export`, {})).folder;
    const typed = $("#panel textarea")?.value;
    draw(r);
    if (typed) $("#panel textarea").value = typed;
    $("#live").textContent = `Saved in ${shown.saved}`;
    [...document.querySelectorAll("#panel button")].find((b) => b.textContent === "Save as a folder")?.focus();
  } catch (e) {
    $("#run-error").textContent = e.message;
  }
}

async function decide(id, answer) {
  shown.saved = null; // what was saved is no longer the latest site
  $("#run-error").textContent = "";
  document.querySelectorAll("#panel button").forEach((b) => (b.disabled = true));
  try {
    await api(`runs/${id}/decision`, answer);
    shown.panel = null;
    $("#main").focus({ preventScroll: true }); // the pressed button goes away
  } catch (e) {
    $("#run-error").textContent = e.message;
    document.querySelectorAll("#panel button").forEach((b) => (b.disabled = false));
  }
  watch(id);
}

// what became of each wish, in the pipeline's own words: "applied: ...", "not applied: ...", "reverted: ...", "undone: ..."
function changes(r) {
  const item = (e, n) => {
    const [, how, what] = e.result.match(/^(applied|not applied|reverted|undone): ?(.*)$/s) ?? [, "", e.result];
    const partly = how === "applied" && what.includes("NOT done:");
    const word = partly ? "Partly done" : { applied: "Done", undone: "Taken back" }[how] ?? "Not done";
    return el("li", { className: word === "Done" ? "" : partly ? "partly" : how === "undone" ? "undone" : "failed" }, el("b", {}, e.request), el("span", {}, how === "undone" ? word : `${word}: ${what.replace(/(\w+)\.(\w+) now says/g, "$1 $2 now says")}`),
      ...(n === r.undo && r.gate && !r.busy ? [el("button", { type: "button", className: "quiet small", onclick: () => decide(r.id, { action: "undo", edit: n }) }, "Undo")] : []));
  };
  const now = r.working_on ? [el("li", { className: "partly" }, el("b", {}, r.working_on), el("span", {}, r.busy ? "Working on it" : "Not finished"))] : [];
  return r.edits.length || now.length ? [el("h3", {}, "Your changes"), el("ol", { className: "changes" }, ...r.edits.map(item), ...now)] : [];
}

// nothing is sent from here: the owner uploads the saved folder on the host's own page
function online() {
  const to = (name, href) => el("a", { href, target: "_blank", rel: "noopener noreferrer" }, name);
  return [el("h3", {}, "Put it online"), el("ol", {},
    el("li", {}, "Open ", to("Cloudflare Drop", "https://www.cloudflare.com/drop/"), " or ", to("Netlify Drop", "https://app.netlify.com/drop"), "."),
    el("li", {}, 'Drag the folder called "site", from the saved folder, onto that page. You get a web address.'),
    el("li", {}, "Sign up there within an hour to keep it. Without an account the site is taken down."))];
}

function panel(r) {
  const act = (words, answer, quiet) => el("button", { type: "button", className: quiet ? "quiet" : "", onclick: () => decide(r.id, answer) }, words);
  if (r.busy) return r.edits?.length || r.working_on ? changes(r) : [];
  if (r.gate === "design") {
    const wish = el("textarea", { rows: 3 }), many = r.designs.length > 1, d = r.designs[shown.choice], letter = LETTERS[shown.choice];
    const choice = many ? { choice: shown.choice } : {};
    return [el("h2", {}, many ? "Which design do you like?" : "Do you like this design?"),
      el("p", {}, many ? "The words are the same in all of them. Press a picture to see that design large. These are drafts; your site is made after you approve." : "This is a draft. Your site is made after you approve."),
      ...(d ? [el("h3", {}, many ? `Design ${letter}` : "Why this look"), el("p", {}, d.why), el("p", { className: "hint" }, `Fonts: ${d.fonts}`)] : []),
      act(many ? `Approve design ${letter}` : "Approve and build", { action: "approve", version: r.version, ...choice }),
      ...(r.demo ? [el("p", { className: "hint" }, "Asking for a different design needs the AI model; the demo has only these.")] : [
        el("label", {}, many ? `Or say what should be different in design ${letter}` : "Or say what should be different", wish),
        el("button", { type: "button", className: "quiet", onclick: () => decide(r.id, { action: "edit", version: r.version, feedback: wish.value, ...choice }) }, "Make a new design")]),
      act("Stop here", { action: "reject", version: r.version }, true)];
  }
  if (r.step >= 4 && (r.gate || r.status === "done")) {
    const fixed = r.rounds.filter((x) => x.result === "won").length;
    const open = r.gate && r.status !== "done", wish = el("textarea", { rows: 3 });
    const ask = !open ? [] : r.suggestions
      ? [el("h3", {}, "Changes you can try in the demo"), ...r.suggestions.map((c) => el("button", { type: "button", className: "quiet wide", onclick: () => decide(r.id, { action: "edit", request: c }) }, c))]
      : [el("label", {}, "What should be different?", el("span", { className: "hint" }, "One wish at a time works best. New words go in quotes."), wish),
        el("button", { type: "button", onclick: () => decide(r.id, { action: "edit", request: wish.value }) }, "Change it")];
    if (!r.build_ok) return [el("h2", {}, "The site could not be built"),
      el("p", {}, "Often the internet connection dropped while packages were downloading. Check it, then try again. Nothing you wrote is lost."),
      ...(open ? [act("Try again", { action: "check" })] : []), el("h3", {}, "What the build said"), el("code", {}, r.build_log)];
    return [el("h2", {}, r.status === "done" ? "Finished" : "Your site is built"),
      ...(r.unchecked ? [el("p", {}, "The checks ran before your latest changes."), ...(open ? [act("Check again", { action: "check" }, true)] : [])] : []),
      r.unchecked ? "" : r.audit_passed ? el("p", {}, "All checks passed.") : el("div", {}, el("p", {}, "Open points from the checks:"), el("ul", {}, ...r.audit_issues.map((i) => el("li", {}, i.slice(0, 200))))),
      ...(fixed ? [el("p", {}, `${fixed} problem${fixed > 1 ? "s" : ""} found and repaired along the way.`)] : []),
      ...changes(r), ...ask,
      ...(r.build_ok ? [el("h3", {}, "Save"), el("p", {}, "A folder with the finished pages. Double-click index.html to look at them, or upload them to any web host."),
        el("button", { type: "button", className: "quiet", onclick: () => save(r) }, "Save as a folder"),
        ...(shown.saved ? [el("p", {}, "Saved in ", el("code", {}, shown.saved)), ...online()] : [])] : []),
      ...(r.status === "done" ? [] : [el("h3", {}, "Finish")]),
      ...(r.status === "done" ? [act("Open it again to change it", { action: "reopen" }, true), el("p", {}, el("a", { href: "#", className: "button" }, "Make another site"))] : r.gate ? [
        el("p", { className: "hint" }, "You can leave and come back at any time. A finished site can be opened again."), act("Finish", { action: "done" }, true)] : [])];
  }
  if (r.status === "rejected") return [el("h2", {}, "Stopped"), el("p", {}, "Nothing was built."), el("a", { href: "#", className: "button" }, "Start again")];
  return [el("h2", {}, r.error ? "This step did not work" : "This stopped halfway"), ...changes(r), act(r.error ? "Try again" : "Continue", { action: "continue" })];
}

// the designs beside each other; the one that is pressed is shown large below them
function designs(r) {
  const many = r.gate === "design" && !r.busy && r.designs.length > 1;
  $("#designs").hidden = !many;
  const key = many ? r.id + r.version : "";
  if (key === shown.designs) return;
  shown.designs = key;
  $("#designs").replaceChildren(...(many ? r.designs : []).map((d, n) => el("button", { type: "button", ariaPressed: String(n === shown.choice), onclick: (e) => {
    shown.choice = n;
    document.querySelectorAll("#designs button").forEach((b) => (b.ariaPressed = String(b === e.currentTarget)));
    const typed = $("#panel textarea")?.value;
    draw(r);
    if (typed) $("#panel textarea").value = typed;
  } }, ...(d.picture ? [el("img", { src: d.picture, alt: "" })] : []), el("span", {}, `Design ${LETTERS[n]}`))));
}

function frame(r) {
  const site = r.step >= 4 && r.site, design = !site && !r.busy && r.step >= 1 && r.status !== "rejected";
  const draft = design && r.designs?.[shown.choice];
  const src = draft ? draft.page ?? draft.sheet : site ? `${site}?v=${JSON.stringify([r.edits, r.unchecked]).length}` : (design ? `/preview/${r.id}/${r.version}` : "");
  if (r.busy && shown.src) return; // keep looking at the site or the design while something is made
  $("#frame").hidden = $(".frame-top").hidden = !src;
  $("#empty").hidden = !!src;
  $("#empty").textContent = r.busy ? "The design appears here." : "";
  if (src === shown.src) return;
  shown.src = src;
  shown.site = !!site;
  if (!site) $("#frame").className = "";
  $("#frame-title").textContent = $("#frame").title = site ? "Your site" : r.designs?.length > 1 ? `Design ${LETTERS[shown.choice]}` : `Design ${r.version}`;
  const size = (words, phone) => el("button", { type: "button", className: "quiet", ariaPressed: String(phone === ($("#frame").className === "phone")), onclick: (e) => {
    $("#frame").className = phone ? "phone" : "";
    e.target.parentElement.querySelectorAll("button").forEach((b) => (b.ariaPressed = String(b === e.target)));
  } }, words);
  const tab = (words, address) => el("button", { type: "button", className: "quiet", ariaPressed: String(address === src), onclick: (e) => {
    $("#frame").contentWindow.location.replace(address);
    $("#frame-title").textContent = $("#frame").title = address === src ? "Your site" : "Before the last change";
    e.target.parentElement.querySelectorAll("button").forEach((b) => (b.ariaPressed = String(b === e.target)));
  } }, words);
  const compare = r.before ? [el("span", { className: "pair", role: "group", ariaLabel: "Last change" }, tab("Before", r.before), tab("After", src))] : [];
  $("#frame-tools").replaceChildren(...compare, ...(site || draft?.page ? [el("span", { className: "pair", role: "group", ariaLabel: "Width" }, size("Computer", false), size("Phone", true)), el("a", { href: src, target: "_blank", rel: "noopener" }, "Open in a new tab")] : []));
  // replace() keeps the frame out of the back button's history
  if (src) $("#frame").contentWindow.location.replace(src);
}

function draw(r) {
  if (!r.designs?.[shown.choice]) shown.choice = 0;
  $("#name").textContent = r.name;
  document.title = `${r.busy ? "Working" : r.gate ? "Your turn" : "SiteTailor"}: ${r.name}`;
  const at = r.status === "rejected" ? 1 : r.step;
  $("#steps").replaceChildren(...STEPS.map(([name, what], n) => {
    const done = n < at, now = n === at && r.status !== "rejected";
    const waits = now && !r.busy;
    const e = el("li", { className: done ? "done" : now ? (r.busy ? "now busy" : "now") : "" }, el("b", {}, name),
      el("small", {}, done && n !== 1 && r.seconds[n] >= 1 ? `Done in ${time(r.seconds[n])}` : done ? "Done" : now && r.busy ? `${n === 4 ? "Working on your change" : what} (${time(r.elapsed)})` : waits && r.gate ? (n === 4 ? "Waiting for you: change it or finish" : "Waiting for you") : waits ? "Stopped" : what));
    if (now) e.setAttribute("aria-current", "step");
    return e;
  }));
  const key = JSON.stringify([r.busy, r.edits, r.unchecked, r.gate, r.version, r.status, r.step, r.error, shown.choice, shown.saved]);
  if (key !== shown.panel) { // only when something changed, so that half-typed words stay
    shown.panel = key;
    $("#panel").replaceChildren(...panel(r));
    $("#run-error").textContent = r.error ?? "";
    $("#live").textContent = r.busy ? `${STEPS[Math.min(at, 4)][0]}: working` : r.edits?.length ? $("#panel .changes li:last-child span").textContent : $("#panel h2")?.textContent ?? "";
  }
  designs(r);
  frame(r);
}

async function watch(id) {
  clearTimeout(timer);
  let again = 1000;
  try {
    const r = await api("runs/" + id);
    if (location.hash.slice(1) !== id) return;
    if (shown.offline) $("#run-error").textContent = "";
    shown.offline = false;
    draw(r);
    if (!r.busy) again = 5000; // the terminal can move the same run on
  } catch (e) {
    $("#run-error").textContent = e.message;
    if (!e.offline) return;
    shown.offline = true;
    again = 5000;
  }
  if (location.hash.slice(1) === id) timer = setTimeout(watch, again, id);
}

function route() {
  clearTimeout(timer);
  const id = location.hash.slice(1);
  if (!id) return void home();
  shown = { choice: 0 };
  $("#home").hidden = true;
  $("#run").hidden = false;
  $("#panel").replaceChildren();
  $("#steps").replaceChildren();
  $("#name").textContent = "";
  $("#run-error").textContent = "";
  scrollTo(0, 0);
  $("#main").focus();
  watch(id);
}
addEventListener("hashchange", route);
$(".skip").onclick = (e) => { e.preventDefault(); $("#main").focus(); };
serviceRow();
serviceRow();
restoreDraft();
route();
