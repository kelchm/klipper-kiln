import { Link } from "./link.js";
import { controls } from "./controls.js";
import { nowView, warnings } from "./now.js";
import { programs } from "./programs.js";
import { logbook } from "./logbook.js";
import { button, div } from "./ui.js";

const $ = (id) => document.getElementById(id);
const tabs = [...document.querySelectorAll("[data-tab]")];
const link = new Link(paint, reset, report);
const firing = controls(link, report, () => go("now"));
const renderNow = nowView($("now"), firing, go);
let page = "now",
  lastWarning,
  lastActive;

function message(text, kind) {
  const box = div(
    "notice row " + kind,
    text,
    button("Dismiss", () => box.remove(), "link"),
  );
  $("messages").append(box);
}
function report(text) {
  message(text, "bad");
}
function saved(text) {
  message(text, "ok");
}

function reset() {
  firing.reset();
  for (const id of ["programs", "logbook", "now", "messages", "active"]) $(id).replaceChildren();
  lastActive = null;
  page = "now";
  go(page);
  report("Controller restarted. Drafts and confirmations were discarded.");
}

function go(name) {
  page = name;
  firing.close();
  for (const tab of tabs) {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("on", active);
    tab.setAttribute("aria-current", active ? "page" : "false");
    $(tab.dataset.tab).hidden = !active;
    if (active) document.title = "Kiln · " + tab.textContent.trim();
  }
  const root = $(name);
  const ctx = { root, link, report, saved, review: firing.review, confirm: firing.confirm };
  if (name === "programs" && (!root.childElementCount || root.dataset.reload)) {
    delete root.dataset.reload;
    programs(ctx);
  }
  if (name === "logbook" && (!root.childElementCount || root.dataset.list)) logbook(ctx);
  paint(link.view());
  window.scrollTo(0, 0);
}

function paint(state) {
  const { kiln: k, age, stale, live } = state;
  firing.refresh(state);
  document.body.classList.toggle("stale", stale);
  document.body.classList.toggle("startable", live && k.actions.includes("start"));
  const seconds = Number.isFinite(age) ? " · " + Math.max(0, Math.floor(age)) + "s ago" : "";
  $("connection").textContent = (stale ? "Stale" : "Live") + seconds;
  const key = JSON.stringify([
    stale,
    live,
    k?.fault,
    stale && k?.fault && Math.floor(age),
    k?.interrupted,
    k?.heatsink_warn && k.heatsink_c,
    k?.levelled_off_c,
    k?.change,
    k?.record.error,
    k?.sensor.problem,
  ]);
  if (key !== lastWarning) {
    $("warnings").replaceChildren(...warnings(state));
    lastWarning = key;
  }
  if (!stale && page === "programs" && $("programs").dataset.reload) return go(page);
  const active =
    page === "now"
      ? ""
      : stale
        ? "Check kiln"
        : k.state === "idle"
          ? ""
          : (k.name ?? "Kiln") + " · " + k.state;
  if (lastActive !== active) {
    $("active").replaceChildren();
    if (active) $("active").append(button(active + " · View now ›", () => go("now"), "activeLink"));
    lastActive = active;
  }
  // Expire the hidden page too, so returning to Now never reveals cached status.
  renderNow(state);
}

for (const tab of tabs) tab.onclick = () => go(tab.dataset.tab);
go("now");
link.start();
