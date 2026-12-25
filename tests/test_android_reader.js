"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
// The hosted Node binary does not search Debian's node-jsdom path.
let JSDOM;
try {
    ({JSDOM} = require("jsdom"));
} catch (error) {
    if (error.code !== "MODULE_NOT_FOUND") throw error;
    ({JSDOM} = require("/usr/share/nodejs/jsdom"));
}

test("private mobile reader waits for Android and routes reads and writes through its port", async () => {
    const asset = name => fs.readFileSync(path.join(__dirname, "../dashboard/static", name), "utf8");
    const dom = new JSDOM(asset("index.html"), {url: "https://deck.invalid/mobile", runScripts: "outside-only"});
    const {window} = dom;
    const calls = [];
    const article = {id: "123", title: "Phone", sources: [1], html: "<p>Content</p>", read: false};
    const port = {
        postMessage(payload) {
            const request = JSON.parse(payload);
            calls.push(request);
            const {id, path, body} = request;
            const data = path === "/api/sources"
                ? {groups: [{name: "News", id: 1, sources: [{name: "Example", id: 1}]}],
                   sections: ["News"], source_names: {"1": "Example"}, total_unarchived: 1}
                : path.startsWith("/api/articles?") ? {articles: [article], more: false}
                : path.startsWith("/api/articles/") ? article
                : {state_change: {id: body.id, sources: [1], field: "read", previous: false, value: true}};
            queueMicrotask(() => port.onmessage({data: JSON.stringify({id, data})}));
        }
    };
    const turn = () => new Promise(resolve => setImmediate(resolve));
    const query = selector => window.document.querySelector(selector);
    try {
        window.HTMLElement.prototype.scrollIntoView = () => {};
        window.eval(asset("app.js"));
        assert.equal(calls.length, 0);
        window.dispatchEvent(new window.MessageEvent("message", {data: "deck-android", ports: [port]}));
        await turn();
        assert.equal(calls[0].path, "/api/sources");
        assert.equal(query("#mobile-settings").hidden, true);
        assert.doesNotMatch(query("#sources").textContent, /OPML|Source Health/);
        query(".source").click();
        await turn();
        query(".item-open").click();
        await turn();
        assert.equal(query(".content").textContent, "Content");
        assert.deepEqual(calls.map(r => r.path.split("?")[0]),
            ["/api/sources", "/api/articles", "/api/articles/123", "/api/read"]);
        assert.deepEqual(calls[3].body, {id: "123", read: true});
    } finally {
        window.close();
    }
});
