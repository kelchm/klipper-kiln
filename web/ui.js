import { degrees, duration, rate } from "./curve.js";

export function el(tag, cls = "", ...children) {
  const element = document.createElement(tag);
  element.className = cls;
  element.append(...children.flat().filter((c) => c != null && c !== false));
  return element;
}
export const div = (cls, ...children) => el("div", cls, ...children);
export const small = (text) => el("small", "", text);
export const bold = (text) => el("b", "", text);
export const card = (...children) => div("card", ...children);
export const stack = (...children) => div("stack", ...children);
export const row = (...children) => div("row", ...children);
export const actions = (...children) => div("actions", ...children);
export const title = (name, description, action) =>
  div("row title", div("", el("h1", "", name), small(description)), action);
export const stat = (name, value) => div("", small(name), bold(value));
export const legend = () => div("legend", el("span", "", "Measured"), el("span", "", "Plan"));
export const notice = (heading, text, bad = false) =>
  div(bad ? "notice bad" : "notice", bold(heading), text);
export const cone = (p) => (p.cone ? "Cone " + p.cone : "No cone");
export const cones = [
  ...Array.from({ length: 22 }, (_, i) => "0" + (22 - i)),
  ...Array.from({ length: 10 }, (_, i) => String(i + 1)),
];

export function button(label, click, cls = "") {
  const b = el("button", cls, label);
  b.type = "button";
  b.onclick = click;
  return b;
}
export function deleteButton(ctx, label, subject, message, remove) {
  return button(
    label,
    () => ctx.confirm("Delete " + subject + "?", message, label, remove),
    "link remove connected",
  );
}
export function tile(name, info, click) {
  const b = button(el("span", "", bold(name), small(info)), click, "tile");
  b.append(el("span", "chevron", "›"));
  return b;
}
export const field = (text, input) => el("label", "field", text, input);
export function input(value = "", type = "text") {
  const node = el(type === "textarea" ? "textarea" : "input");
  if (type !== "textarea") node.type = type;
  node.value = value;
  return node;
}
export function numeric(value = "") {
  const node = input(value);
  node.inputMode = "decimal";
  node.onfocus = () => node.select();
  return node;
}
export function check(text, checked = false) {
  const box = input("", "checkbox");
  box.checked = checked;
  return { box, label: el("label", "check", box, text) };
}
export function select(options, value) {
  const node = el("select");
  for (const option of options) {
    const [key, label] = Array.isArray(option) ? option : [option, option];
    node.add(new Option(label, key));
  }
  node.value = value;
  return node;
}
export function segmentDirection(step, previousTarget) {
  return previousTarget > step.target_c ? "Cool" : "Heat";
}
export function steps(plan, cool, current = null, first = 1) {
  const rows = plan.map((step, i) => {
    const direction = segmentDirection(step, plan[i - 1]?.target_c);
    const info = [
      i + 1 < first ? "Skipped" : "",
      rate(step),
      step.hold_s ? "Hold " + duration(step.hold_s) : "",
    ];
    return el(
      "li",
      i + 1 === current ? "here" : "",
      el("span", "step", i + 1),
      div(
        "",
        bold(direction + " to " + degrees(step.target_c)),
        small(info.filter(Boolean).join(" · ")),
        step.label && small(step.label),
      ),
    );
  });
  rows.push(
    el(
      "li",
      current === "cooling" ? "here" : "",
      el("span", "step", "↘"),
      div("", bold("Natural cooling"), small("Heat off · Complete at " + degrees(cool ?? 100))),
    ),
  );
  return el("ol", "steps", rows);
}
