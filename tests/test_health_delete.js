"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

async function setup() {
    const requests = [], alerts = [], reloads = [], prompts = [];
    let confirm = true, fail = false, dialog;
    function node(tag) {
        return {tag, children: [], value: "", append(...xs) { this.children.push(...xs); },
            prepend(...xs) { this.children.unshift(...xs); }, replaceChildren(...xs) { this.children = xs; },
            setAttribute() {}, addEventListener() {}, showModal() {}, remove() {}};
    }
    const document = {querySelector: () => ({}), querySelectorAll: () => [], addEventListener() {},
        createElement: node, body: {append(d) { dialog = d; }}};
    const rows = ["Broken", "Other"].map((name, i) => ({id: i+1, name, folder: "News",
        diagnosis: "Index failed", total: 0, counts: {}, index: {status: "failed"}, feeds: [], errors: []}));
    const context = vm.createContext({document, reloads,
        window: {confirm: question => { prompts.push(question); return confirm; }, alert: msg => alerts.push(msg)},
        fetch: async (url, opts) => {
            if (!opts) return {ok: true, json: async () => rows};
            requests.push([url, JSON.parse(opts.body)]);
            return {ok: !fail, json: async () => fail ? {error: "Wait for current imports"} : {}};
        }});
    const js = fs.readFileSync(path.join(__dirname, "../dashboard/static/app.js"), "utf8");
    vm.runInContext(js.replace(/\bloadSources\(\);\s*$/, ""), context);
    await vm.runInContext("loadSources = async (...args) => reloads.push(args); showSourceHealth()", context);
    function buttons(n = dialog) {
        return [n, ...n.children.flatMap(c => buttons(c))].filter(c => c.tag === "button" && c.textContent === "Delete");
    }
    return {buttons, requests, alerts, reloads, prompts, cancel() { confirm = false; }, fail() { fail = true; }};
}

test("health delete targets one subscription and refreshes sidebar", async () => {
    const ui = await setup();
    assert.equal(ui.buttons().length, 2);
    await ui.buttons()[0].onclick();
    assert.deepEqual(ui.requests, [["/api/source-action", {id: 1, action: "delete"}]]);
    assert.match(ui.prompts[0], /Broken.*Downloaded articles will be kept/);
    assert.equal(ui.buttons().length, 1);
    assert.equal(ui.reloads.length, 1);
});

test("cancel or server failure leaves subscription visible", async () => {
    const cancelled = await setup();
    cancelled.cancel();
    await cancelled.buttons()[0].onclick();
    assert.equal(cancelled.requests.length, 0);
    assert.equal(cancelled.buttons().length, 2);
    const failed = await setup();
    failed.fail();
    await failed.buttons()[0].onclick();
    assert.deepEqual(failed.alerts, ["Wait for current imports"]);
    assert.equal(failed.buttons().length, 2);
    assert.equal(failed.reloads.length, 0);
});
