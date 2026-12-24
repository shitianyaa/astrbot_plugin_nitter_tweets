"use strict";

// Minimal DOM for exercising the real h(), controls, drawer and view transitions.
class Node {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.events = {};
    this.className = "";
    this.classList = { add: name => { this.className += " " + name; } };
    this.disabled = this.checked = false;
  }
  setAttribute(name, value) { this[name] = name === "hidden" ? true : value; }
  addEventListener(name, callback) { this.events[name] = callback; }
  fire(name) { return this.events[name]({ target: this, preventDefault() {} }); }
  reportValidity() { return true; }
  focus() {}
  appendChild(child) { child.parent = this; this.children.push(child); }
  append(...children) { children.forEach(child => this.appendChild(child)); }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  replaceWith(...nodes) {
    const siblings = this.parent.children;
    nodes.forEach(node => { node.parent = this.parent; });
    siblings.splice(siblings.indexOf(this), 1, ...nodes);
  }
  remove() { this.replaceWith(); }
  get textContent() { return [this.text, ...this.children.map(n => n.textContent)].filter(Boolean).join(" "); }
  set textContent(value) { this.text = value; this.children = []; }
  matches(selector) {
    const attr = selector.match(/^(.*?)\[(.+?)(?:="(.*?)")?\]$/);
    if (attr) {
      const [, prefix, name, value] = attr;
      const key = name.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase());
      const actual = this[name] ?? this.dataset[key];
      return (!prefix || this.matches(prefix)) && (value === undefined ? actual != null : actual === value);
    }
    if (selector.startsWith(".")) return this.className.split(/\s+/).includes(selector.slice(1));
    if (selector.startsWith("#")) return this.id === selector.slice(1);
    return this.tag === selector;
  }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

document.createElement = tag => new Node(tag);
document.createTextNode = text => Object.assign(new Node("#text"), { text });
document.getElementById = id => els.sheetBody.querySelector("#" + id);
const window = { matchMedia: () => ({ matches: true }) };
const CSS = { escape: key => key };
function requestAnimationFrame(callback) { callback(); }
function setTimeout() {}
function setBusy() {}
function hideAlert() {}
const notices = [];
function showAlert(message, level) { notices.push({ message, level }); }
Object.assign(els, { tabs: [], views: [] });
for (const name of ["configView", "detailSheet", "sheetBody", "sheetFooter", "sheetTitle", "groupsGrid"]) {
  els[name] = new Node("div");
}

function editGroup(group) {
  state.view = "groups";
  state.groups = [group];
  state.groupDrafts = {};
  syncGroupDrafts();
  openGroupSheet(group.group_id);
  return state.groupDrafts[group.group_id];
}
function toggleInput(label) {
  return els.sheetBody.querySelectorAll(".toggle").find(n => n.textContent === label)?.querySelector("input");
}
