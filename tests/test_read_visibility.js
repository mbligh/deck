// Run with: node --test tests/test_read_visibility.js
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function setup() {
    function element(tag) {
        const classes = new Set();
        return {tagName: tag.toUpperCase(), hidden:false, children:[],
            set className(value) { classes.clear(); value.split(" ").forEach(v=>classes.add(v)); },
            classList: {add: v=>classes.add(v), remove: v=>classes.delete(v),
                contains: v=>classes.has(v), toggle(v, on) { if(on) classes.add(v); else classes.delete(v); }},
            append(...nodes) { this.children.push(...nodes); },
            replaceChildren(...nodes) { this.children = nodes; },
            querySelectorAll(selector) { return this.children.filter(n=>n.classList.contains(selector.slice(1))); },
            querySelector(selector) { return this.querySelectorAll(selector)[0]; },
        };
    }
    const articleList = element("div"), reader = element("div");
    const count = {textContent:2};
    const source = {hidden:false, sourceNames:["A"], querySelector:()=>count, hasAttribute:()=>true};
    const folder = {hidden:false, querySelectorAll:()=>[source]};
    const sources = {querySelectorAll: selector=>selector.startsWith("details") ? [folder] : [source]};
    const document = {
        querySelector: selector=>({"#sources":sources,"#articles":articleList,"#reader":reader}[selector] || {}),
        querySelectorAll:()=>[], addEventListener(){}, createElement:element,
    };
    const data = [
        {id:"1",title:"One",sources:["A"],read:false},
        {id:"2",title:"Two",sources:["A"],read:false},
        {id:"3",title:"Three",sources:["B"],read:false},
        {id:"4",title:"Four",sources:["B"],read:false}
    ];
    const context = vm.createContext({document, URLSearchParams, data, requests:[], detailCalls:[]});
    const code = fs.readFileSync(path.join(__dirname,"../dashboard/static/app.js"),"utf8");
    vm.runInContext(code.replace(/\nloadSources\(\);\s*$/, "") + `
        api = async url => {
            const query = new URLSearchParams(url.split("?")[1]);
            requests.push(Number(query.get("offset")));
            const matching = data.filter(a => query.get("view_read")==="1" || !a.read);
            const start = Number(query.get("offset"));
            return {articles:matching.slice(start,start+2),more:matching.length>start+2};
        };
        loadDetail = async (id, mark) => {detailCalls.push([id,mark]);};
        writeRead = async ({sources}) => {
            for (const a of data) if (!sources.length || a.sources.some(n=>sources.includes(n))) a.read=true;
            applyCounts({total:0,groups:[{sources:[{name:"A",count:0}]}]});
        };
    `,context);
    const rows = () => articleList.querySelectorAll(".item");
    return {context,data,rows,source,folder,count};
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
    context.applyCounts({total:0,groups:[{sources:[{name:"A",count:0}]}]});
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
    await context.markSourcesRead(["A"]);
    assert.equal(context.requests.length,1);
    assert.equal(rows().length,2);
    assert.ok(rows().every(r=>!r.hidden && r.classList.contains("read")));
    assert.equal(context.detailCalls.length,2);
    await context.loadList(true);
    assert.equal(context.requests[1],0);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
});

test("View Read pagination does not adjust for read-state changes", async () => {
    const {context,data,rows} = setup();
    vm.runInContext("viewRead = true",context);
    await context.loadList();
    data[0].read=true;
    context.updateItemRead(rows()[0],true);
    await context.loadList(true);
    assert.equal(context.requests[1],2);
    assert.deepEqual(rows().map(r=>r.articleId),["1","2","3","4"]);
});
