"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup() {
    const menus = [], requests = [], prompts = [], alerts = [], reloads = [], marks = [], archives = [], confirms = [], gets = [];
    let answer = "Renamed";
    const document = {
        querySelector: () => ({}),
        querySelectorAll: () => [],
        addEventListener() {},
        createElement: () => ({
            children: [], style: {}, offsetWidth: 100, offsetHeight: 100,
            append(...children) { this.children.push(...children); },
            setAttribute(name, value) { this[name] = value; },
            getBoundingClientRect() { return {left: 925, right: 990, top: 780}; },
            querySelector() { return this.children[0]; },
            focus() { this.focused = true; },
            select() { this.selected = true; },
            showModal() { this.open = true; },
            addEventListener() {},
            remove() { this.removed = true; }
        }),
        body: {append(menu) { menus.push(menu); }}
    };
    const context = vm.createContext({
        document, innerWidth: 1000, innerHeight: 800,
        window: {
            prompt(question, value) { prompts.push([question, value]); return answer; },
            alert(message) { alerts.push(message); },
            confirm(question) { confirms.push(question); return false; }
        },
        fetch: async (url, opts) => {
            if (!opts) {
                gets.push(url);
                return {ok: true, json: async () => ({name:"BBC News", urls:["https://example.org/rss?x=1&y=2", "https://example.org/other.xml"]})};
            }
            requests.push([url, JSON.parse(opts.body)]);
            return {ok: true, json: async () => ({})};
        },
        reloads, marks, archives
    });
    const js = fs.readFileSync(path.join(__dirname, "../dashboard/static/app.js"), "utf8");
    vm.runInContext(js.replace(/\bloadSources\(\);\s*$/, ""), context);
    vm.runInContext('loadSources = async (...args) => reloads.push(args); sourceLabels.set(1, "BBC News"); markSourcesRead = async names => marks.push(Array.from(names)); archiveAll = async (id, folder) => archives.push([id, folder]);', context);
    function open(folder, action = "Rename…") {
        vm.runInContext('showSourceMenu({preventDefault(){}, clientX: 20, clientY: 20}, ' +
            (folder ? '3, null, [1, 2], "News"' : '1, "News"') + ')', context);
        return menus.at(-1).children.find(el => el.textContent === action);
    }
    return {context, open, menus, gets, requests, prompts, alerts, reloads, marks, archives, confirms, answer: value => answer = value};
}

test("source rename posts stable ID, prompts with display name, and reloads", async () => {
    const ui = setup();
    await ui.open(false).onclick();
    assert.deepEqual(ui.prompts, [["New source name:", "BBC News"]]);
    assert.deepEqual(ui.requests, [["/api/source-action", {id: 1, action: "rename", new_name: "Renamed"}]]);
    assert.equal(ui.reloads.length, 1);
    assert.equal(vm.runInContext('metadata({sources: [1, 2]})', ui.context), "BBC News, 2");
    assert.deepEqual(ui.alerts, []);
});

test("folder rename posts folder action; cancelling changes nothing", async () => {
    const ui = setup();
    await ui.open(true).onclick();
    assert.deepEqual(ui.requests, [["/api/source-action", {id: 3, action: "rename-folder", new_name: "Renamed"}]]);
    assert.deepEqual(ui.prompts, [["New folder name:", "News"]]);
    ui.answer(null);
    await ui.open(true).onclick();
    assert.equal(ui.requests.length, 1);
});

test("right-click archives both sections and individual feeds without confirmation", async () => {
    const ui = setup();
    assert.equal(ui.open(false, "Mark all read"), undefined);
    assert.equal(ui.open(true, "Mark all read"), undefined);
    await ui.open(false, "Archive all").onclick();
    await ui.open(true, "Archive all").onclick();
    assert.deepEqual(ui.marks, []);
    assert.deepEqual(ui.archives.map(args => Array.from(args)), [[1, false], [3, true]]);
    assert.deepEqual(ui.confirms, []);
    await ui.open(false, "Delete feed").onclick();
    await ui.open(true, "Delete folder").onclick();
    assert.equal(ui.confirms.length, 2);
    assert.deepEqual(ui.requests, []);
});


test("section choices appear in a flyout and preserve stable source ID", async () => {
    const ui = setup();
    vm.runInContext('sections = ["News", "Technology", "Science"]', ui.context);
    const move = ui.open(false, "Move to section ›");
    const parent = ui.menus.at(-1);
    assert.equal(move["aria-expanded"], "false");
    assert.ok(!parent.children.some(el => ["Technology", "Science", "New section…"].includes(el.textContent)));
    move.onmouseenter();
    const submenu = ui.menus.at(-1);
    assert.equal(move["aria-expanded"], "true");
    assert.deepEqual(submenu.children.map(el => el.textContent), ["Technology", "Science", "New section…"]);
    assert.equal(submenu.style.left, "826px"); // Opens to the left when right side has no room.
    assert.equal(submenu.style.top, "700px"); // Stays within the viewport.
    await submenu.children[0].onclick();
    assert.deepEqual(ui.requests, [["/api/source-action", {id:1, action:"move", section:"Technology"}]]);
    assert.equal(submenu.removed, true);
    assert.equal(parent.removed, true);

    const next = ui.open(false, "Move to section ›");
    next.onclick({stopPropagation(){}, detail:0});
    const children = ui.menus.at(-1).children;
    ui.answer("  New folder  ");
    await children.at(-1).onclick();
    assert.deepEqual(ui.requests.at(-1), ["/api/source-action", {id:1, action:"move", section:"New folder"}]);
    assert.equal(ui.open(true, "Move to section ›"), undefined);
});

test("RSS action appears only for configured RSS feeds and displays exact URLs without changing source", async () => {
    const ui = setup();
    assert.equal(ui.open(false, "Show RSS URL…"), undefined);
    vm.runInContext('rssSources = new Set([1])', ui.context);
    assert.equal(ui.open(true, "Show RSS URL…"), undefined);
    await ui.open(false, "Show RSS URL…").onclick();
    assert.deepEqual(ui.gets, ["/api/source-rss?id=1"]);
    const dialog = ui.menus.at(-1);
    assert.equal(dialog.open, true);
    assert.equal(dialog.children[1].readOnly, true);
    assert.equal(dialog.children[1].selected, true);
    assert.equal(dialog.children[1].value, "https://example.org/rss?x=1&y=2\nhttps://example.org/other.xml");
    assert.deepEqual(ui.requests, []);
});

test("source and folder exclusion are independent menu toggles", async () => {
    const ui = setup();
    vm.runInContext('lastCounts = {groups: [{id:3, exclude_from_all:false, sources:[{id:1, exclude_from_all:false}]}]}', ui.context);
    const source = ui.open(false, "☐ Exclude from all");
    assert.equal(source.role, "menuitemcheckbox");
    assert.equal(source["aria-checked"], "false");
    await source.onclick();
    assert.deepEqual(ui.requests.at(-1), ["/api/source-action", {id:1, action:"exclude"}]);

    vm.runInContext('lastCounts.groups[0].sources[0].exclude_from_all = true', ui.context);
    const included = ui.open(false, "✓ Exclude from all");
    assert.equal(included["aria-checked"], "true");
    await included.onclick();
    assert.deepEqual(ui.requests.at(-1), ["/api/source-action", {id:1, action:"include"}]);

    const folder = ui.open(true, "☐ Exclude from all");
    await folder.onclick();
    assert.deepEqual(ui.requests.at(-1), ["/api/source-action", {id:3, action:"exclude-folder"}]);
    vm.runInContext('lastCounts.groups[0].exclude_from_all = true', ui.context);
    const restored = ui.open(true, "✓ Exclude from all");
    assert.equal(restored["aria-checked"], "true");
    await restored.onclick();
    assert.deepEqual(ui.requests.at(-1), ["/api/source-action", {id:3, action:"include-folder"}]);
    assert.equal(ui.reloads.length, 4);
    assert.deepEqual(ui.alerts, []);
});
