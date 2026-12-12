// Run with: node --test tests/test_read_visibility.js
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function setup({realDetail = false} = {}) {
    const callbacks = [];
    function element(tag) {
        const classes = new Set();
        return {tagName: tag.toUpperCase(), hidden:false, children:[],
            set className(value) { classes.clear(); value.split(" ").forEach(v=>classes.add(v)); },
            classList: {add: v=>classes.add(v), remove: v=>classes.delete(v),
                contains: v=>classes.has(v), toggle(v, on) { if(on) classes.add(v); else classes.delete(v); }},
            addEventListener() {}, setAttribute(name, value) { this[name] = value; },
            append(...nodes) { this.children.push(...nodes); },
            replaceChildren(...nodes) { this.children = nodes; },
            querySelectorAll(selector) { return this.children.filter(n=>n.classList.contains(selector.slice(1))); },
            querySelector(selector) { return this.querySelectorAll(selector)[0]; },
        };
    }
    const articleList = element("div"), reader = element("div");
    const count = {textContent:2};
    const source = {hidden:false, sourceNames:[1], querySelector:()=>count, hasAttribute:()=>true};
    const folder = {hidden:false, querySelectorAll:()=>[source]};
    const sources = {querySelectorAll: selector=>selector.startsWith("details") ? [folder] : [source]};
    const document = {
        querySelector: selector=>({"#sources":sources,"#articles":articleList,"#reader":reader}[selector] || {}),
        querySelectorAll:()=>[], addEventListener(type, callback){ if (type === "keydown") callbacks.push(callback); },
        createElement:element, createTextNode:text=>({textContent:text}),
    };
    const data = [
        {id:"1",title:"One",sources:[1],read:false},
        {id:"2",title:"Two",sources:[1],read:false},
        {id:"3",title:"Three",sources:[2],read:false},
        {id:"4",title:"Four",sources:[2],read:false}
    ];
    const context = vm.createContext({document, URLSearchParams, data, requests:[], detailCalls:[], readCalls:[], bookmarkCalls:[], realDetail});
    const code = fs.readFileSync(path.join(__dirname,"../dashboard/static/app.js"),"utf8");
    vm.runInContext(code.replace(/\nloadSources\(\);\s*$/, "") + `
        api = async url => {
            if (url.startsWith("/api/articles/")) {
                detailCalls.push(url);
                return data.find(a => a.id === url.split("/").at(-1));
            }
            const query = new URLSearchParams(url.split("?")[1]);
            requests.push(Number(query.get("offset")));
            const matching = data.filter(a => query.get("view")==="all" || (query.get("view")==="bookmarked" ? a.bookmarked : !a.read));
            const start = Number(query.get("offset"));
            return {articles:matching.slice(start,start+2),more:matching.length>start+2};
        };
        if (!realDetail) loadDetail = async (id, mark) => {detailCalls.push([id,mark]);};
        writeState = async (path, {id, bookmarked}) => {
            bookmarkCalls.push([id, bookmarked]);
            data.find(a => a.id === id).bookmarked = bookmarked;
            applyCounts({total:data.filter(a=>!a.read).length, total_all:data.length,
                total_bookmarked:data.filter(a=>a.bookmarked).length,
                groups:[{sources:[{id:1,count:2,all_count:2,bookmark_count:data.filter(a=>a.sources.includes(1)&&a.bookmarked).length}]}]});
        };
        writeRead = async ({sources, id, read}) => {
            if (id) {
                readCalls.push([id, read]);
                data.find(a => a.id === id).read = read;
                return;
            }
            for (const a of data) if (!sources.length || a.sources.some(n=>sources.includes(n))) a.read=true;
            applyCounts({total:0,groups:[{sources:[{id:1,name:"A",count:0}]}]});
        };
    `,context);
    const rows = () => articleList.querySelectorAll(".item");
    const key = async (key, options = {}) => {
        let prevented = false;
        await callbacks.at(-1)({key, target:{closest:()=>null},
            preventDefault(){prevented = true;}, ...options});
        return prevented;
    };
    return {context,data,rows,source,folder,count,reader,key};
}

test("read rows remain visible and append offset counts unread rows only", async () => {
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
    assert.equal(context.requests[1],0);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
    await context.loadList();
    assert.deepEqual(rows().map(r=>r.articleId),["3","4"]);
});

test("unread counts update immediately, visibility updates at list reset", async () => {
    const {context,source,folder,count} = setup();
    await context.loadList();
    context.applyCounts({total:0,groups:[{sources:[{id:1,name:"A",count:0}]}]});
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
    assert.equal(context.requests[1],0);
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
    test(shortcut + " marks read without navigating or replacing the article", async () => {
        const {context, data, rows, reader, key} = setup({realDetail:true});
        await context.loadList();
        await new Promise(resolve => setImmediate(resolve));
        const [first, second] = rows();
        const page = reader.children[0];
        const toggle = page.children[1].children.at(-1);
        assert.equal(toggle.textContent, "Mark read");
        reader.scrollTop = 321;
        assert.equal(await key(shortcut), true);
        assert.equal(data[0].read, true);
        assert.equal(data[1].read, false);
        assert.equal(first.classList.contains("read"), true);
        assert.equal(first.classList.contains("selected"), true);
        assert.equal(second.classList.contains("selected"), false);
        assert.equal(toggle.textContent, "Mark unread");
        assert.equal(reader.children[0], page);
        assert.equal(reader.scrollTop, 321);
        assert.equal(context.detailCalls.length, 1);
        assert.equal(context.requests.length, 1);
        assert.equal(rows().length, 2);
        await key(shortcut);
        assert.equal(context.readCalls.length, 1);
        await toggle.onclick();
        assert.equal(data[0].read, false);
        await key(shortcut);
        assert.equal(data[0].read, true);
        assert.equal(context.readCalls.length, 3);
    });
}

test("read shortcuts ignore editing targets, modifiers and absent selection", async () => {
    const {context, data, key} = setup({realDetail:true});
    await key("Backspace");
    await context.loadList();
    for (const shortcut of ["Backspace", "Delete"]) {
        assert.equal(await key(shortcut, {target:{closest:()=>({})}}), false);
        assert.equal(await key(shortcut, {ctrlKey:true}), false);
        assert.equal(await key(shortcut, {defaultPrevented:true}), false);
    }
    assert.equal(data[0].read, false);
    assert.equal(context.readCalls.length, 0);
});

test("bookmark controls synchronize without selecting, reading or reloading", async () => {
    const {context,data,rows,reader} = setup({realDetail:true});
    await context.loadList();
    await new Promise(resolve => setImmediate(resolve));
    const [first,second] = rows();
    const page = reader.children[0];
    const detailBookmark = page.children[1].children.at(-3);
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
