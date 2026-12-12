// Run with: node --test tests/test_navigation.js
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup() {
    const handlers = {};
    const callbacks = [];
    const feeds = [];
    const items = [];
    const articles = {querySelectorAll: () => items, querySelector: () => null};
    const sources = {querySelectorAll: () => feeds};
    const document = {
        querySelector: s => s === "#sources" ? sources : articles,
        querySelectorAll: () => [],
        addEventListener: (type, handler) => {
            if (type === "keydown") callbacks.push(handler);
        }
    };
    const code = fs.readFileSync(path.join(__dirname, "../dashboard/static/app.js"), "utf8");
    const context = vm.createContext({document, feeds, items, handlers, calls: []});
    // Do not contact the API on startup. Stub list requests; use the actual
    // source selection and keyboard navigation handlers.
    vm.runInContext(code.replace(/\nloadSources\(\);\s*$/, "") + `
        loadList = async (append, markFirst) => {
            calls.push([filter.join(","), append, markFirst]);
            if (!append) {
                listVersion++;
                selectedItem = null;
                items.length = 0;
            }
            if (selectedSource.failure) return undefined;
            const first = selectedSource.pages.shift() || null;
            if (first) {
                items.push(first);
                if (!append) selectedItem = first;
            }
            return first;
        };
        handlers.current = (source, item) => {
            selectedSource = source;
            filter = source.sourceNames;
            selectedItem = item;
            items.splice(0, items.length, ...(item ? [item] : []));
        };
        handlers.selected = () => selectedSource;
    `, context);
    const feed = (name, folder, {hidden = false, pages = [], aggregate = false, failure = false, count = hidden ? 0 : 1} = {}) => {
        const b = {sourceNames:[name], hidden, pages, failure,
            classList:{add(){}, remove(){}}, scrollIntoView(){},
            hasAttribute: () => !aggregate, closest: () => folder,
            querySelector: () => ({textContent: count})};
        if (!aggregate) feeds.push(b);
        return b;
    };
    const folder = () => {
        const g = {open:false, hidden:false, querySelectorAll:() => feeds.filter(f=>f.closest()===g)};
        return g;
    };
    const item = () => ({hidden:false, clicked:0, click(){this.clicked++;}, scrollIntoView(){}});
    const key = async (key = "ArrowDown") => {
        await callbacks.at(-1)({key, target:{closest:()=>null}, preventDefault(){}});
    };
    return {context, handlers, articles, feed, folder, item, key};
}

test("end of feed skips hidden and stale empty feeds, opens next folder and marks first", async () => {
    const {context, handlers, feed, folder, item, key} = setup();
    const news = folder(), tech = folder();
    const a = feed("A", news, {hidden:true});
    feed("B", news, {hidden:false, count:0}); // Became empty during the current reading session.
    feed("C", news);
    const d = feed("D", tech, {pages:[item()]});
    handlers.current(a, item());
    await key();
    assert.equal(handlers.selected(), d);
    assert.equal(tech.open, true);
    assert.equal(JSON.stringify(context.calls), '[["C",false,true],["D",false,true]]');
    await key();
    assert.equal(context.calls.length, 2); // Final feed does not wrap.
});

test("within-feed and pagination navigation take priority", async () => {
    const {context, handlers, articles, feed, folder, item, key} = setup();
    const news = folder(), first = item(), second = item(), page = item();
    const a = feed("A",news,{pages:[page]});
    feed("B",news,{pages:[item()]});
    handlers.current(a, first);
    context.items.push(second);
    await key();
    assert.equal(second.clicked, 1);
    handlers.current(a, second);
    articles.querySelector = () => ({remove(){}});
    await key();
    assert.equal(page.clicked, 1);
    assert.equal(handlers.selected(),a);
    assert.equal(context.calls[0][1],true);
});

test("folder aggregate advances past its own feeds, All articles does not advance", async () => {
    const {handlers, feed, folder, item, key} = setup();
    const news = folder(), tech = folder();
    feed("A",news);
    feed("B",news);
    const c = feed("C",tech,{pages:[item()]});
    const allNews = feed("All news",news,{aggregate:true});
    handlers.current(allNews,item());
    await key();
    assert.equal(handlers.selected(),c);
    const all = feed("All articles",null,{aggregate:true});
    handlers.current(all,item());
    await key();
    assert.equal(handlers.selected(),all);
});

test("failed next-feed request is not silently skipped", async () => {
    const {handlers, feed, folder, item, key} = setup();
    const news = folder();
    const a = feed("A",news);
    const b = feed("B",news,{failure:true});
    feed("C",news,{pages:[item()]});
    handlers.current(a,item());
    await key();
    assert.equal(handlers.selected(),b);
});

test("up-arrow at start retains current feed", async () => {
    const {handlers, feed, folder, item, key} = setup();
    const news = folder();
    const a = feed("A",news);
    const b = feed("B",news);
    handlers.current(b,item());
    await key("ArrowUp");
    assert.equal(handlers.selected(),b);
});
