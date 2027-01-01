// Run with: node --test tests/test_read_visibility.js
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function setup({realDetail = false, mobileMode = false} = {}) {
    const callbacks = [], timers = [];
    function element(tag) {
        const classes = new Set();
        return {tagName: tag.toUpperCase(), hidden:false, children:[],
            set className(value) { classes.clear(); value.split(" ").forEach(v=>classes.add(v)); },
            classList: {add: v=>classes.add(v), remove: v=>classes.delete(v),
                contains: v=>classes.has(v), toggle(v, on) { if(on) classes.add(v); else classes.delete(v); }},
            addEventListener() {}, focus() {}, scrollIntoView() {}, setAttribute(name, value) { this[name] = value; },
            append(...nodes) { for (const n of nodes) { n.parent = this; this.children.push(n); } },
            insertBefore(node, before) {
                node.parent = this;
                const index = before ? this.children.indexOf(before) : this.children.length;
                assert.ok(index >= 0);
                this.children.splice(index, 0, node);
            },
            remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); },
            replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
            querySelectorAll(selector) { return this.children.filter(n=>n.classList.contains(selector.slice(1))); },
            querySelector(selector) { return this.querySelectorAll(selector)[0] || this.children.map(n => n.querySelector?.(selector)).find(Boolean); },
        };
    }
    const articleList = element("div"), reader = element("div");
    const deck = element("main");
    deck.dataset = {};
    articleList.style = {};
    // A minimal scroll layout with variable-height rows, a nonzero viewport
    // origin, and actual scrollTop clamping (including short lists).
    const height = node => node.articleId ? (node.articleId === "5" ? 77 : 50) : 30;
    let scroll = 0, viewportHeight = 85;
    const contentHeight = () => articleList.children.reduce((sum, node) => sum + height(node), 0);
    Object.defineProperties(articleList, {
        clientHeight: {
            get: () => mobileMode && deck.dataset.pane !== "articles" ? 0 : viewportHeight,
            set: value => { viewportHeight = value; }
        },
        clientTop: {value: 0},
        lastElementChild: {get: () => articleList.children.at(-1)},
        scrollTop: {
            get: () => scroll,
            set: value => {
                const max = Math.max(0, contentHeight() + (parseFloat(articleList.style.paddingBottom) || 0) - articleList.clientHeight);
                scroll = Math.min(max, Math.max(0, value));
            }
        }
    });
    articleList.getBoundingClientRect = () => ({top: 20, bottom: 20 + articleList.clientHeight});
    const originalAppend = articleList.append, originalInsert = articleList.insertBefore;
    function layout(node) {
        node.getBoundingClientRect = () => {
            const index = articleList.children.indexOf(node);
            const top = 20 + articleList.children.slice(0, index).reduce((sum, row) => sum + height(row), 0) - scroll;
            return {top, bottom: top + height(node)};
        };
    }
    articleList.append = (...nodes) => { nodes.forEach(layout); originalAppend.call(articleList, ...nodes); };
    articleList.insertBefore = (node, before) => { layout(node); originalInsert.call(articleList, node, before); };
    const count = {textContent:2};
    const source = {hidden:false, sourceNames:[1], querySelector:()=>count, hasAttribute:()=>true};
    const folder = {hidden:false, querySelectorAll:()=>[source]};
    const sources = {querySelectorAll: selector=>selector.startsWith("details") ? [folder] : [source],
        querySelector: () => null, focus() {}};
    const toolbar = new Map();
    const document = {
        querySelector(selector) {
            const known = {"#deck":deck,"#sources":sources,"#articles":articleList,"#reader":reader};
            if (selector in known) return known[selector];
            if (selector === "dialog[open]") return null;
            if (!toolbar.has(selector)) toolbar.set(selector, element("button"));
            return toolbar.get(selector);
        },
        getElementById(id) { return this.querySelector("#" + id); },
        querySelectorAll:()=>[], addEventListener(type, callback){ if (type === "keydown") callbacks.push(callback); },
        createElement:element, createTextNode:text=>({textContent:text}),
    };
    const data = [
        {id:"1",title:"One",sources:[1],read:false},
        {id:"2",title:"Two",sources:[1],read:false},
        {id:"3",title:"Three",sources:[2],read:false},
        {id:"4",title:"Four",sources:[2],read:false}
    ];
    data.forEach((a,i) => { a.sort_time = 100-i; });
    const context = vm.createContext({document, URLSearchParams, data, requests:[], detailCalls:[], readCalls:[], bookmarkCalls:[], archiveCalls:[], realDetail,
        refreshRequests:[], refreshResult:null, setInterval(fn, ms) { timers.push({fn, ms}); }});
    if (mobileMode) context.window = {
        location: {pathname: "/mobile", origin: "https://deck.invalid"}, addEventListener() {}
    };
    const code = fs.readFileSync(path.join(__dirname,"../dashboard/static/app.js"),"utf8");
    vm.runInContext(code.replace(/\nloadSources\(\);\s*$/, "") + `
        api = async url => {
            if (url.startsWith("/api/refresh?")) {
                refreshRequests.push(url);
                return await refreshResult;
            }
            if (url.startsWith("/api/articles/")) {
                detailCalls.push(url);
                return data.find(a => a.id === url.split("/").at(-1));
            }
            const query = new URLSearchParams(url.split("?")[1]);
            requests.push(Number(query.get("offset")));
            const requestedSources = query.getAll("source").map(Number);
            const matching = data.filter(a => (!requestedSources.length || a.sources.some(id=>requestedSources.includes(id))) &&
                (query.get("view")==="all" || (query.get("view")==="bookmarked" ? a.bookmarked : !a.archived)));
            const start = Number(query.get("offset"));
            return {articles:matching.slice(start,start+2),more:matching.length>start+2};
        };
        if (!realDetail) loadDetail = async (id, mark) => {detailCalls.push([id,mark]);};
        writeState = async (path, {id, bookmarked, archived, action, folder_id, source_id}) => {
            if (path === "/api/archive") {
                if (action === "all") {
                    archiveCalls.push([action, folder_id ?? null, source_id ?? null]);
                    for (const a of data) if (a.sources.includes(source_id ?? 1)) a.archived = true;
                } else {
                    archiveCalls.push([id, archived]);
                    data.find(a => a.id === id).archived = archived;
                }
            } else {
                bookmarkCalls.push([id, bookmarked]);
                data.find(a => a.id === id).bookmarked = bookmarked;
            }
            applyCounts({total_unarchived:data.filter(a=>!a.archived).length, total_all:data.length,
                total_bookmarked:data.filter(a=>a.bookmarked).length,
                groups:[{sources:[1,2,3,4].map(id=>({id,unarchived_count:data.filter(a=>a.sources.includes(id)&&!a.archived).length,
                    all_count:data.filter(a=>a.sources.includes(id)).length,bookmark_count:data.filter(a=>a.sources.includes(id)&&a.bookmarked).length}))}]});
        };
        writeRead = async ({sources, id, read}) => {
            if (id) {
                readCalls.push([id, read]);
                data.find(a => a.id === id).read = read;
                return;
            }
            for (const a of data) if (!sources.length || a.sources.some(n=>sources.includes(n))) a.read=true;
            applyCounts({total_unarchived:2,groups:[{sources:[{id:1,name:"A",unarchived_count:2}]}]});
        };
    `,context);
    const rows = () => articleList.querySelectorAll(".item");
    const key = async (key, options = {}) => {
        let prevented = false;
        await callbacks.at(-1)({key, target:{closest:()=>null},
            preventDefault(){prevented = true;}, ...options});
        return prevented;
    };
    return {context,data,rows,source,folder,count,reader,key,timers,articleList,deck};
}

test("read rows remain visible across reloads and pagination", async () => {
    const {context,data,rows} = setup();
    await context.loadList();
    const [first,second] = rows();
    data[0].read=true;
    context.updateItemRead(first,true);
    context.selectItem(second);
    assert.equal(first.hidden,false);
    assert.equal(first.classList.contains("read"),true);
    context.selectItem(first);
    assert.equal(first.classList.contains("selected"),true);
    data[1].read=true;
    context.updateItemRead(second,true);
    await context.loadList(true);
    assert.equal(context.requests[1],2);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
    await context.loadList();
    assert.deepEqual(rows().map(r=>r.articleId),["1","2"]);
});

test("unarchived counts update immediately, visibility updates at list reset", async () => {
    const {context,source,folder,count} = setup();
    await context.loadList();
    context.applyCounts({total_unarchived:0,groups:[{sources:[{id:1,name:"A",unarchived_count:0}]}]});
    assert.equal(count.textContent,0);
    assert.equal(source.hidden,false);
    assert.equal(folder.hidden,false);
    await context.loadList();
    assert.equal(source.hidden,true);
    assert.equal(folder.hidden,true);
});

test("bulk read updates visible rows without reloading and refreshes selection toggle", async () => {
    const {context,rows} = setup();
    await context.loadList();
    await context.markSourcesRead([1]);
    assert.equal(context.requests.length,1);
    assert.equal(rows().length,2);
    assert.ok(rows().every(r=>!r.hidden && r.classList.contains("read")));
    assert.equal(context.detailCalls.length,2);
    await context.loadList(true);
    assert.equal(context.requests[1],2);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
});

test("View All pagination does not adjust for read-state changes", async () => {
    const {context,data,rows} = setup();
    vm.runInContext('viewMode = "all"',context);
    await context.loadList();
    data[0].read=true;
    context.updateItemRead(rows()[0],true);
    await context.loadList(true);
    assert.equal(context.requests[1],2);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
});


for (const shortcut of ["Backspace", "Delete"]) {
    test(shortcut + " archives without changing read status and advances selection", async () => {
        const {context, data, rows, reader, key} = setup({realDetail:true});
        await context.loadList();
        await new Promise(resolve => setImmediate(resolve));
        const [first, second] = rows();
        assert.equal(await key(shortcut), true);
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(data[0].archived, true);
        assert.equal(data[0].read, false);
        assert.equal(data[1].read, false);
        assert.equal(second.classList.contains("selected"), true);
        assert.equal(rows().length, 1);
        assert.equal(context.archiveCalls.length, 1);
        assert.equal(context.readCalls.length, 0);
        assert.equal(vm.runInContext("offset",context), 1);
        await context.loadList(true);
        assert.equal(context.requests.at(-1), 1);
        assert.deepEqual(rows().map(r=>r.articleId),["2","3","4"]);
        await context.loadList();
        assert.deepEqual(rows().map(r=>r.articleId),["2","3"]);
    });
}
// Build a sidebar with section-wide and individual-feed rows in DOM order.
function navigationSetup() {
    const fixture = setup();
    const {context} = fixture;
    vm.runInContext(`
        var navigationFolders = [[1,2],[3,4]].map(ids => {
            const folder = {hidden:false, open:false};
            const buttons = ids.map(id => {
                const b = sourceButton("Feed " + id, 1, [id]);
                b.hasAttribute = attr => attr === "data-feed";
                b.closest = () => folder;
                b.scrollIntoView = () => {};
                return b;
            });
            const all = sourceButton("All section", "", ids);
            all.hasAttribute = () => false;
            all.closest = () => folder;
            folder.all = all;
            folder.buttons = buttons;
            folder.querySelectorAll = () => buttons;
            folder.querySelector = selector => selector === ".source:not([data-feed])" ? all : null;
            all.scrollIntoView = () => {};
            return folder;
        });
        sources.querySelectorAll = selector => selector.startsWith("details") ? navigationFolders :
            navigationFolders.flatMap(folder => selector === ".source" ? [folder.all, ...folder.buttons] : folder.buttons);
    `,context);
    return {...fixture, folders:context.navigationFolders};
}

test("archiving the final article in a section advances to the next nonempty section without reading it", async () => {
    const {context,data,rows,folders,key} = navigationSetup();
    data[1].archived = true;
    data[2].sources = [3];
    data[3].sources = [4];
    await context.selectSource(folders[0].all);
    assert.deepEqual(rows().map(r=>r.articleId), ["1"]);
    await key("Delete");
    assert.equal(data[0].archived,true);
    assert.deepEqual(rows().map(r=>r.articleId), ["3","4"]);
    assert.equal(rows()[0].classList.contains("selected"),true);
    assert.equal(folders[1].all.classList.contains("selected"),true);
    assert.equal(folders[1].open,true);
    assert.deepEqual(Array.from(context.detailCalls.at(-1)), ["3",false]);
    assert.equal(context.readCalls.length,0);
});

test("archiving the last feed article skips empty feeds and does not wrap at the end", async () => {
    const {context,data,rows,folders,key} = navigationSetup();
    data[1].archived = true;
    data[2].archived = true;
    data[3].sources = [4];
    await context.selectSource(folders[0].buttons[0]);
    await key("Backspace");
    assert.deepEqual(rows().map(r=>r.articleId), ["4"]);
    assert.equal(folders[1].buttons[1].classList.contains("selected"),true);
    await key("Delete");
    assert.equal(rows().length,0);
    assert.equal(folders[1].buttons[1].classList.contains("selected"),true);
    assert.equal(context.readCalls.length,0);
});

test("archiving the last loaded article reloads remaining articles before crossing feeds", async () => {
    const {context,data,rows,folders,key} = navigationSetup();
    data[2].sources = [1];
    data[3].sources = [4];
    await context.selectSource(folders[0].buttons[0]);
    assert.deepEqual(rows().map(r=>r.articleId), ["1","2"]);
    await key("Delete");
    await key("Delete");
    assert.deepEqual(rows().map(r=>r.articleId), ["3"]);
    assert.equal(folders[0].buttons[0].classList.contains("selected"),true);
    assert.deepEqual(Array.from(context.detailCalls.at(-1)), ["3",false]);
});

test("section archive reloads from the first page without marking articles read", async () => {
    const {context, data, rows} = setup();
    data[0].read = true;
    data[1].bookmarked = true;
    await context.loadList();
    await context.archiveAll(9, true);
    assert.deepEqual(context.archiveCalls.map(x=>Array.from(x)), [["all",9,null]]);
    assert.deepEqual(rows().map(r=>r.articleId), ["3","4"]);
    assert.deepEqual(data.map(a=>Boolean(a.archived)), [true,true,false,false]);
    assert.deepEqual(data.map(a=>a.read), [true,false,false,false]);
    assert.equal(data[1].bookmarked,true);
    assert.equal(context.readCalls.length,0);
    assert.equal(context.requests.at(-1),0);
});

test("feed archive sends source ID, not folder ID, and preserves read flags", async () => {
    const {context, data, rows} = setup();
    await context.loadList();
    await context.archiveAll(1, false);
    assert.deepEqual(context.archiveCalls.map(x=>Array.from(x)), [["all",null,1]]);
    assert.deepEqual(rows().map(r=>r.articleId), ["3","4"]);
    assert.deepEqual(data.map(a=>a.read), [false,false,false,false]);
    assert.deepEqual(data.map(a=>Boolean(a.archived)), [true,true,false,false]);
});

test("All and Bookmarked keep archived rows; archive can be undone without changing read state", async () => {
    for (const mode of ["all", "bookmarked"]) {
        const {context, data, rows, reader, key} = setup({realDetail:true});
        data.forEach(a=>{a.bookmarked=true;});
        vm.runInContext('viewMode = "'+mode+'"',context);
        await context.loadList();
        await new Promise(resolve => setImmediate(resolve));
        const page = reader.children[0];
        const toggle = page.children[1].children.at(-3);
        const archive = page.children[1].children.at(-1);
        assert.equal(toggle.textContent,"Mark read");
        await toggle.onclick();
        assert.equal(data[0].read,true);
        assert.equal(await key("Delete"),true);
        assert.equal(data[0].archived,true);
        assert.equal(data[0].read,true);
        assert.equal(rows()[0].classList.contains("selected"),true);
        assert.equal(rows()[0].classList.contains("archived"),true);
        assert.equal(archive.textContent,"Unarchive");
        assert.equal(reader.children[0],page);
        await key("Delete");
        assert.equal(context.archiveCalls.length,1);
        await archive.onclick();
        assert.equal(data[0].archived,false);
        assert.equal(data[0].read,true);
        assert.equal(archive.textContent,"Archive");
        assert.equal(rows()[0].classList.contains("archived"),false);
        assert.equal(vm.runInContext("offset",context),2);
    }
});

test("archive shortcuts ignore editing targets, modifiers, repeat and absent selection", async () => {
    const {context, data, key} = setup({realDetail:true});
    await key("Backspace");
    await context.loadList();
    for (const shortcut of ["Backspace", "Delete"]) {
        assert.equal(await key(shortcut, {target:{closest:()=>({})}}), false);
        assert.equal(await key(shortcut, {ctrlKey:true}), false);
        assert.equal(await key(shortcut, {defaultPrevented:true}), false);
        await key(shortcut, {repeat:true});
    }
    assert.equal(data[0].archived, undefined);
    assert.equal(context.archiveCalls.length, 0);
});

test("bookmark controls synchronize without selecting, reading or reloading", async () => {
    const {context,data,rows,reader} = setup({realDetail:true});
    await context.loadList();
    await new Promise(resolve => setImmediate(resolve));
    const [first,second] = rows();
    const page = reader.children[0];
    const detailBookmark = page.children[1].children.at(-5);
    let stopped = false;
    await second.bookmarkButton.onclick({stopPropagation(){stopped=true;}});
    assert.equal(stopped,true);
    assert.equal(data[1].bookmarked,true);
    assert.equal(data[1].read,false);
    assert.equal(first.classList.contains("selected"),true);
    assert.equal(reader.children[0],page);
    assert.equal(second.bookmarkButton["aria-pressed"],"true");
    await detailBookmark.onclick({stopPropagation(){}});
    assert.equal(first.bookmarkButton["aria-pressed"],"true");
    await first.bookmarkButton.onclick({stopPropagation(){}});
    assert.equal(detailBookmark["aria-pressed"],"false");
    assert.equal(data[0].read,false);
    assert.equal(context.readCalls.length,0);
    assert.equal(context.detailCalls.length,1);
    assert.equal(context.requests.length,1);
});

test("View Bookmarked includes read articles and unbookmark adjusts pagination", async () => {
    const {context,data,rows,count} = setup();
    data.forEach(a => {a.bookmarked=true;});
    data[0].read = true;
    vm.runInContext('viewMode = "bookmarked"',context);
    await context.loadList();
    assert.deepEqual(rows().map(r=>r.articleId),["1","2"]);
    await rows()[0].bookmarkButton.onclick({stopPropagation(){}});
    assert.equal(count.textContent,1);
    assert.equal(rows()[0].hidden,false);
    assert.equal(rows()[0].bookmarkButton.bookmarked,false);
    await context.loadList(true);
    assert.equal(context.requests[1],1);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
    await context.loadList();
    assert.deepEqual(rows().map(r=>r.articleId),["2","3"]);
});

function countData(n) {
    return {total_unarchived:n,total_all:n,total_bookmarked:0,
        groups:[{sources:[{id:1,unarchived_count:n,all_count:n,bookmark_count:0}]}]};
}

test("minute refresh inserts arrivals in order without disturbing the reader or selection", async () => {
    const {context,data,rows,reader,source,folder,count,timers,articleList} = setup({realDetail:true});
    await context.loadList();
    await new Promise(resolve=>setImmediate(resolve));
    const [first,second] = rows();
    const page = reader.children[0];
    const previousTop = first.getBoundingClientRect().top;
    assert.equal(articleList.scrollTop, 0);
    reader.scrollTop = 240;
    // Retain articles read this session, as in ordinary navigation.
    data[0].read = true;
    context.updateItemRead(first,true);
    context.applyCounts(countData(1));
    source.hidden = folder.hidden = true;
    const latest = {id:"5",title:"Latest",sources:[1],sort_time:110,read:false};
    const between = {id:"6",title:"Between",sources:[1],sort_time:99.5,read:false};
    data.unshift(latest);
    data.splice(2,0,between);
    context.refreshResult = {counts:countData(3),articles:[latest,data.find(a=>a.id==="1"),between,data.find(a=>a.id==="2")],more:true};
    assert.equal(timers.length,1);
    assert.equal(timers[0].ms,60000);
    await timers[0].fn();
    assert.deepEqual(rows().map(r=>r.articleId),["5","1","6","2"]);
    assert.equal(rows()[1],first);
    assert.equal(rows()[3],second);
    assert.equal(articleList.scrollTop, 77);
    assert.equal(first.getBoundingClientRect().top, previousTop);
    assert.equal(first.classList.contains("selected"),true);
    assert.equal(first.classList.contains("read"),true);
    assert.equal(reader.children[0],page);
    assert.equal(reader.scrollTop,240);
    assert.equal(count.textContent,3);
    assert.equal(source.hidden,false);
    assert.equal(folder.hidden,false);
    assert.equal(context.readCalls.length,0);
    assert.equal(context.detailCalls.length,1);
    assert.equal(vm.runInContext("offset",context),4);
    await timers[0].fn();
    assert.deepEqual(rows().map(r=>r.articleId),["5","1","6","2"]);
    assert.equal(articleList.scrollTop, 77);
});

test("refresh anchors the partial row visible when the response arrives", async () => {
    const {context,data,rows,timers,articleList} = setup();
    await context.loadList();
    await context.loadList(true);
    context.applyCounts(countData(4));
    const second = rows()[1];
    let finish;
    context.refreshResult = new Promise(resolve => { finish = resolve; });
    const pending = timers[0].fn();
    articleList.scrollTop = 65; // User scrolls while the request is pending.
    const before = second.getBoundingClientRect().top;
    const latest = {id:"5",title:"New",sources:[1],sort_time:110};
    const newer = {id:"6",title:"Another",sources:[1],sort_time:109};
    finish({counts:countData(6),articles:[latest,newer,...data],more:false});
    await pending;
    assert.equal(articleList.scrollTop, 65 + 77 + 50);
    assert.equal(second.getBoundingClientRect().top, before);
    articleList.scrollTop = 0;
    assert.equal(rows()[0].articleId, "5");
    assert.equal(rows()[0].getBoundingClientRect().top, 20);
});

test("short lists keep the old first row in place instead of clamping to the bottom", async () => {
    const {context,data,rows,timers,articleList} = setup();
    articleList.clientHeight = 300;
    data.splice(1);
    await context.loadList();
    context.applyCounts(countData(1));
    const first = rows()[0];
    const latest = {id:"5",title:"New",sources:[1],sort_time:110};
    context.refreshResult = {counts:countData(2),articles:[latest,...data],more:false};
    await timers[0].fn();
    assert.equal(articleList.scrollTop, 77);
    assert.equal(first.getBoundingClientRect().top, 20);
    assert.equal(articleList.style.paddingBottom, "250px");
    await context.loadList();
    assert.equal(articleList.scrollTop, 0);
    assert.equal(articleList.style.paddingBottom, "");
});

test("Android preserves the visible list and reader across refreshes, including while the list is hidden", async () => {
    const {context,data,rows,timers,articleList,reader,deck} = setup({mobileMode:true,realDetail:true});
    context.showMobilePane("articles", false);
    await context.loadList();
    await context.loadList(true);
    context.applyCounts(countData(4));
    const oldFirst = rows()[0];
    const latest = {id:"5",title:"New",sources:[1],sort_time:110};
    data.unshift(latest);
    context.refreshResult = {counts:countData(5),articles:[...data],more:false};
    await timers[0].fn();
    assert.equal(articleList.scrollTop, 77);
    assert.equal(oldFirst.getBoundingClientRect().top, 20);

    // Read a partly visible article, then receive another row while the list
    // has display:none and no measurable viewport.
    articleList.scrollTop += 15;
    const before = oldFirst.getBoundingClientRect().top;
    context.selectItem(oldFirst);
    context.showMobilePane("reader", false);
    await context.loadDetail(oldFirst.articleId, false);
    const page = reader.children[0];
    reader.scrollTop = 123;
    assert.equal(articleList.clientHeight, 0);
    const newest = {id:"6",title:"Newer",sources:[1],sort_time:111};
    data.unshift(newest);
    context.refreshResult = {counts:countData(6),articles:[...data],more:false};
    await timers[0].fn();
    assert.equal(deck.dataset.pane, "reader");
    assert.equal(reader.children[0], page);
    assert.equal(reader.scrollTop, 123);
    oldFirst.querySelector(".item-open").scrollIntoView = () => assert.fail("Back must not reveal a partial selected row");
    assert.equal(context.mobileBack(), true);
    assert.equal(deck.dataset.pane, "articles");
    assert.equal(articleList.scrollTop, 77 + 15 + 50);
    assert.equal(oldFirst.getBoundingClientRect().top, before);
    assert.equal(oldFirst.classList.contains("selected"), true);
    assert.deepEqual(rows().map(r=>r.articleId), ["6","5","1","2","3","4"]);
});

test("background request doesn't block navigation and stale or overlapping replies are discarded", async () => {
    const {context,data,rows,timers} = setup();
    await context.loadList();
    context.applyCounts(countData(4));
    let finish;
    context.refreshResult = new Promise(resolve=>{finish=resolve;});
    const pending = timers[0].fn();
    await timers[0].fn();
    assert.equal(context.refreshRequests.length,1);
    await context.loadList(true);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
    finish({counts:countData(99),articles:[{id:"stale",title:"Stale",sources:[1],sort_time:110}],more:false});
    await pending;
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
    assert.equal(context.refreshRequests.length,1);
});

test("poll failure leaves current rows and a later tick recovers; stale read write is fenced", async () => {
    const {context,data,rows,timers,count} = setup();
    await context.loadList();
    context.applyCounts(countData(4));
    context.refreshResult = Promise.reject(new Error("Atlas unavailable"));
    await timers[0].fn();
    assert.deepEqual(rows().map(r=>r.articleId),["1","2"]);
    let finish;
    context.refreshResult = new Promise(resolve=>{finish=resolve;});
    const pending = timers[0].fn();
    vm.runInContext("refreshGeneration++; pendingWrites++",context);
    finish({counts:countData(99),articles:[],more:false});
    await pending;
    assert.equal(count.textContent,4);
    vm.runInContext("pendingWrites--",context);
    context.refreshResult = {counts:countData(5),articles:[{id:"5",title:"New",sources:[1],sort_time:101},...data.slice(0,2)],more:true};
    await timers[0].fn();
    assert.deepEqual(rows().map(r=>r.articleId),["5","1","2"]);
});

test("refresh re-bases pagination and avoids duplicates when new rows displace old ones", async () => {
    const {context,data,rows,timers,articleList} = setup();
    await context.loadList();
    context.applyCounts(countData(4));
    const newRow = {id:"5",title:"New",sources:[1],sort_time:101,read:false};
    data.unshift(newRow);
    context.refreshResult = {counts:countData(5),articles:data.slice(0,2),more:true};
    await timers[0].fn();
    assert.deepEqual(rows().map(r=>r.articleId),["5","1","2"]);
    assert.equal(rows()[2].inPrefix,false);
    articleList.querySelector(".more").remove();
    await context.loadList(true);
    assert.equal(context.requests.at(-1),2);
    assert.deepEqual(rows().map(r=>r.articleId),["5","1","2","3"]);
    assert.equal(vm.runInContext("offset",context),4);
    assert.equal(rows()[2].inPrefix,true);
});

test("All articles explains unsubscribed articles and shared memberships in each view", () => {
    const {context} = setup();
    context.breakdown = {total_unarchived:347, total_all:1760, total_bookmarked:8,
        archived:{unarchived_count:246, all_count:250, bookmark_count:2},
        overlap:{unarchived_count:7, all_count:10, bookmark_count:1}};
    assert.equal(vm.runInContext("totalCountTitle(breakdown)", context),
        "347 in subscribed feeds = 347 total (340 unique articles; 7 shared feed memberships); 246 from unsubscribed feeds excluded");
    vm.runInContext('viewMode = "all"', context);
    assert.equal(vm.runInContext("totalCountTitle(breakdown)", context),
        "1760 in subscribed feeds = 1760 total (1750 unique articles; 10 shared feed memberships); 250 from unsubscribed feeds excluded");
    vm.runInContext('viewMode = "bookmarked"', context);
    assert.equal(vm.runInContext("totalCountTitle(breakdown)", context),
        "6 in subscribed feeds + 2 bookmarked from unsubscribed feeds = 8 total (7 unique articles; 1 shared feed membership)");
});

test("a newly nonempty feed is visible immediately after counts change", () => {
    const {context,source,folder,count} = setup();
    source.hidden = folder.hidden = true;
    context.applyCounts(countData(3));
    assert.equal(count.textContent,3);
    assert.equal(source.hidden,false);
    assert.equal(folder.hidden,false);
});

test("View is a top-level menu immediately before the hamburger, defaulting to Unarchived", async () => {
    const {context} = setup();
    const toolbar = vm.runInContext("addSourceControl().children[0]",context);
    const [plus,view,menu] = toolbar.children;
    assert.equal(plus.textContent,"+");
    assert.equal(view.children[0].textContent,"View");
    assert.equal(menu.children[0].textContent,"☰");
    const options = view.children[1].children;
    assert.deepEqual(options.map(b=>b.textContent),["All","Unarchived","Bookmarked"]);
    assert.equal(options[1]["aria-pressed"],"true");
    assert.ok(menu.children[1].children.every(b=>!b.textContent?.startsWith("View")));
    await options[0].onclick();
    assert.equal(vm.runInContext("viewMode",context),"all");
    assert.equal(options[0]["aria-pressed"],"true");
    assert.equal(options[1]["aria-pressed"],"false");
});


test("confirmed state deltas update cached sidebar counts and shared memberships without a recount", () => {
    const {context,count} = setup();
    context.initialCounts = {
        total:3,total_unarchived:3,total_all:3,total_bookmarked:0,
        groups:[{sources:[
            {id:1,count:2,unarchived_count:2,all_count:2,bookmark_count:0},
            {id:2,count:1,unarchived_count:1,all_count:1,bookmark_count:0}
        ]}],
        archived:{count:1,unarchived_count:1},overlap:{count:1,unarchived_count:1}
    };
    vm.runInContext("applyCounts(initialCounts)",context);
    vm.runInContext('applyStateChange({sources:[1,2,9],field:"read",previous:false,value:true})',context);
    assert.equal(count.textContent,2);
    assert.equal(context.initialCounts.total,1);
    assert.equal(context.initialCounts.total_unarchived,3);
    assert.equal(context.initialCounts.overlap.count,0);
    vm.runInContext('applyStateChange({sources:[1,2,9],field:"archived",previous:false,value:true})',context);
    assert.equal(count.textContent,1);
    assert.equal(context.initialCounts.total_unarchived,1);
    assert.equal(context.initialCounts.overlap.unarchived_count,0);
    vm.runInContext('applyStateChange({sources:[1,2,9],field:"archived",previous:true,value:true})',context);
    assert.equal(context.initialCounts.total_unarchived,1);
    vm.runInContext('applyStateChange({sources:[9],field:"archived",previous:false,value:true})',context);
    assert.equal(context.initialCounts.archived.unarchived_count,0);
    assert.equal(context.initialCounts.total_unarchived,1);
    vm.runInContext('applyStateChange({sources:[1,2,9],field:"archived",previous:true,value:false})',context);
    assert.equal(context.initialCounts.total_unarchived,3);
    assert.equal(context.initialCounts.total_all,3);
    assert.equal(context.initialCounts.overlap.unarchived_count,1);
});

test("PDF defaults use the browser locale, and export controls offer override", () => {
    const {context} = setup();
    assert.equal(vm.runInContext('defaultPDFPaper("en-US")',context),"Letter");
    assert.equal(vm.runInContext('defaultPDFPaper("en-GB")',context),"A4");
    assert.equal(vm.runInContext('defaultPDFPaper("fr-FR")',context),"A4");
    const toolbar = vm.runInContext('exportControls({id:"1",title:"Example"})',context);
    assert.equal(toolbar.children[0].textContent,"Print");
    assert.equal(toolbar.children[1].textContent,"Save");
    assert.deepEqual(toolbar.children[2].children.map(option=>option.value),["auto","Letter","A4"]);
});

test("All articles tooltip uses included overlap but Bookmarked keeps all-source overlap", () => {
    const {context} = setup();
    const data = {total:2, total_all:3, total_unarchived:3, total_bookmarked:4,
        groups:[{exclude_from_all:true,sources:[{exclude_from_all:false}]}],
        overlap:{count:3, all_count:3, unarchived_count:3, bookmark_count:2},
        included_overlap:{count:1, all_count:1, unarchived_count:1, bookmark_count:0},
        archived:{count:0, all_count:0, unarchived_count:0, bookmark_count:0}};
    context.fixtureCounts = data;
    vm.runInContext('viewMode = "all"', context);
    assert.match(vm.runInContext('totalCountTitle(fixtureCounts)', context), /2 unique articles; 1 shared feed membership/);
    vm.runInContext('viewMode = "bookmarked"', context);
    assert.match(vm.runInContext('totalCountTitle(fixtureCounts)', context), /2 shared feed memberships/);
});
