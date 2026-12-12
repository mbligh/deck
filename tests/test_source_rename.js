"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup() {
    const menus = [], requests = [], prompts = [], alerts = [], reloads = [], marks = [], confirms = [];
    let answer = "Renamed";
    const document = {
        querySelector: () => ({}),
        querySelectorAll: () => [],
        addEventListener() {},
        createElement: () => ({
            children: [], style: {}, offsetWidth: 100, offsetHeight: 100,
            append(...children) { this.children.push(...children); },
            remove() {}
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
            requests.push([url, JSON.parse(opts.body)]);
            return {ok: true, json: async () => ({})};
        },
        reloads, marks
    });
    const js = fs.readFileSync(path.join(__dirname, "../dashboard/static/app.js"), "utf8");
    vm.runInContext(js.replace(/\bloadSources\(\);\s*$/, ""), context);
    vm.runInContext('loadSources = async (...args) => reloads.push(args); sourceLabels.set(1, "BBC News"); markSourcesRead = async names => marks.push(Array.from(names));', context);
    function open(folder, action = "Rename…") {
        vm.runInContext('showSourceMenu({preventDefault(){}, clientX: 20, clientY: 20}, ' +
            (folder ? '3, null, [1, 2], "News"' : '1, "News"') + ')', context);
        return menus.at(-1).children.find(el => el.textContent === action);
    }
    return {context, open, requests, prompts, alerts, reloads, marks, confirms, answer: value => answer = value};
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

test("right-click mark all read for feeds and folders requires no confirmation", async () => {
    const ui = setup();
    await ui.open(false, "Mark all read").onclick();
    await ui.open(true, "Mark all read").onclick();
    assert.deepEqual(ui.marks.map(names => Array.from(names)), [[1], [1, 2]]);
    assert.deepEqual(ui.confirms, []);
    await ui.open(false, "Delete feed").onclick();
    await ui.open(true, "Delete folder").onclick();
    assert.equal(ui.confirms.length, 2);
    assert.deepEqual(ui.requests, []);
});
