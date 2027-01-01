"use strict";
const deck = document.querySelector("#deck");
const sources = document.querySelector("#sources");
const articles = document.querySelector("#articles");
const reader = document.querySelector("#reader");
const mobile = typeof window !== "undefined" && window.location?.pathname === "/mobile";
const localReader = mobile && window.location.origin === "https://deck.invalid";
let androidPort;
let requestId = 0;
const readerRequests = new Map();

function readerRequest(path, body) {
    return new Promise((resolve, reject) => {
        const id = ++requestId;
        const timer = setTimeout(() => {
            readerRequests.delete(id);
            reject(new Error("Atlas request timed out. Refresh to check the latest state."));
        }, 60000);
        readerRequests.set(id, result => {
            clearTimeout(timer);
            readerRequests.delete(id);
            if (result.error) reject(new Error(result.error));
            else resolve(result.data);
        });
        androidAction({action: "reader", id, path, body});
    });
}

function showMobilePane(pane, focus = true) {
    if (!mobile) return;
    const previousPane = deck.dataset.pane;
    if (previousPane === "articles" && pane !== "articles") {
        hiddenArticleAnchor = captureArticleAnchor();
        hiddenArticleSelection = selectedItem?.articleId;
    }
    deck.dataset.pane = pane;
    let restoredSelection = false;
    if (pane === "articles" && previousPane !== "articles") {
        restoredSelection = restoreArticleAnchor(hiddenArticleAnchor) &&
            hiddenArticleSelection === selectedItem?.articleId;
        hiddenArticleAnchor = null;
        hiddenArticleSelection = null;
    }
    const reading = pane === "reader";
    document.querySelector("#mobile-back").hidden = pane === "sources";
    document.querySelector("#mobile-previous").hidden = !reading;
    document.querySelector("#mobile-next").hidden = !reading;
    document.querySelector("#mobile-reload").hidden = reading;
    if (pane === "articles" || reading) {
        document.querySelector("#mobile-title").textContent =
            selectedSource?.querySelector(".source-label").textContent || "Articles";
    } else {
        document.querySelector("#mobile-title").textContent = "Deck";
    }
    if (focus) document.getElementById(pane).focus({preventScroll: true});
    return restoredSelection;
}

function mobileBack() {
    const dialog = document.querySelector("dialog[open]");
    if (dialog) { dialog.close(); return true; }
    if (sourceMenu) { closeSourceMenu(); return true; }
    const menu = sources.querySelector(".source-toolbar details[open]");
    if (menu) { menu.open = false; return true; }
    if (deck.dataset.pane === "sources") return false;
    const fromReader = deck.dataset.pane === "reader";
    const restoredSelection = showMobilePane(fromReader ? "articles" : "sources");
    const button = fromReader ? selectedItem?.querySelector(".item-open") : selectedSource;
    button?.focus({preventScroll: true});
    if (!restoredSelection) button?.scrollIntoView({block: "nearest"});
    return true;
}

function setupMobile() {
    deck.classList.add("mobile");
    document.querySelector("#mobile-toolbar").hidden = false;
    for (const pane of [sources, articles, reader]) pane.tabIndex = -1;
    document.querySelector("#mobile-back").onclick = mobileBack;
    document.querySelector("#mobile-previous").onclick = () => navigateArticle(-1);
    document.querySelector("#mobile-next").onclick = () => navigateArticle(1);
    const reload = document.querySelector("#mobile-reload");
    reload.onclick = async () => {
        reload.disabled = true;
        try { await loadSources(null, true); }
        catch (err) { window.alert(err.message); }
        finally { reload.disabled = false; }
    };
    window.addEventListener("message", e => {
        if (e.data !== "deck-android" || e.ports.length !== 1 || androidPort) return;
        androidPort = e.ports[0];
        if (localReader) {
            androidPort.onmessage = event => {
                const result = JSON.parse(event.data);
                readerRequests.get(result.id)?.(result);
            };
            loadSources();
            return;
        }
        const settings = document.querySelector("#mobile-settings");
        settings.hidden = false;
        settings.onclick = () => androidAction({action: "settings"});
    });
    reader.addEventListener("click", e => {
        const link = e.target.closest("a[href]");
        if (androidPort && link) {
            e.preventDefault();
            androidAction({action: "open", url: link.href});
        }
    });
    setupArticleSwipes();
    showMobilePane("sources", false);
}

function setupArticleSwipes() {
    const swipeDistance = 56;
    const dragSlop = 12;
    const directionRatio = 1.5;
    let gesture, suppressClick = false;
    const horizontalDrag = e => {
        const offset = e.clientX - gesture.x;
        const vertical = Math.abs(e.clientY - gesture.y);
        return Math.abs(offset) >= vertical * directionRatio ? offset : 0;
    };
    const resetSwipe = row => {
        row.classList.remove("swipe-dragging", "swipe-ready");
        row.style.removeProperty("--swipe-offset");
    };
    async function commitSwipe(row, offset) {
        row.classList.add("swipe-committing");
        try {
            if (viewMode === "unarchived") {
                row.dataset.swipeDirection = offset > 0 ? "right" : "left";
                row.classList.add("swipe-ready");
                row.style.setProperty("--swipe-offset", offset > 0 ? "100%" : "-100%");
                // Let the row slide away before the normal archive handler can remove it.
                await Promise.allSettled(row.swipeContent.getAnimations().map(animation => animation.finished));
            } else {
                resetSwipe(row);
            }
            await archiveArticle(row.articleId, true);
        } finally {
            resetSwipe(row);
            row.classList.remove("swipe-committing");
        }
    }

    articles.addEventListener("pointerdown", e => {
        if (gesture) resetSwipe(gesture.row);
        gesture = null;
        suppressClick = false;
        if (e.pointerType !== "touch" || !e.isPrimary || deck.dataset.pane !== "articles") return;
        const row = e.target.closest(".item");
        if (row && !row.classList.contains("swipe-committing"))
            gesture = {id: e.pointerId, row, x: e.clientX, y: e.clientY};
    });
    articles.addEventListener("pointermove", e => {
        if (gesture?.id !== e.pointerId) return;
        const {row} = gesture;
        const offset = horizontalDrag(e);
        if (Math.abs(offset) >= dragSlop) suppressClick = true;
        if (!suppressClick || row.archived || pendingArchives.has(row.articleId)) return;
        row.classList.add("swipe-dragging");
        row.classList.toggle("swipe-ready", Math.abs(offset) >= swipeDistance);
        if (offset) row.dataset.swipeDirection = offset > 0 ? "right" : "left";
        row.style.setProperty("--swipe-offset", offset + "px");
    });
    articles.addEventListener("pointercancel", e => {
        if (gesture?.id !== e.pointerId) return;
        resetSwipe(gesture.row);
        gesture = null;
    });
    articles.addEventListener("pointerup", e => {
        if (gesture?.id !== e.pointerId) return;
        const {row} = gesture;
        const offset = horizontalDrag(e);
        gesture = null;
        if (Math.abs(offset) >= dragSlop) suppressClick = true;
        row.classList.remove("swipe-dragging");
        if (deck.dataset.pane === "articles" && articles.contains(row) &&
            Math.abs(offset) >= swipeDistance && !row.archived && !pendingArchives.has(row.articleId)) {
            commitSwipe(row, offset);
        } else {
            resetSwipe(row);
        }
    });
    articles.addEventListener("click", e => {
        if (e.detail === 0 || (!suppressClick && !e.target.closest(".swipe-committing"))) return;
        suppressClick = false;
        e.preventDefault();
        e.stopPropagation();
    }, true);
}

function androidAction(action) {
    androidPort.postMessage(JSON.stringify(action));
}
function element(tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
}
function message(where, text) { where.replaceChildren(element("div", text, "message")); }
async function api(path, options) {
    if (localReader) return readerRequest(path);
    const res = await fetch(path, options);
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
}
function dateLabel(value) {
    if (!value) return "";
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? "" : date.toLocaleString([], {
        month: "short", day: "numeric", year: "numeric", hour: "2-digit", minute: "2-digit"});
}
let sourceLabels = new Map();
function metadata(a) { return [a.sources.map(name => sourceLabels.get(name) || name).join(", "), dateLabel(a.date)].filter(Boolean).join(" · "); }
let filter = [], offset = 0, listVersion = 0, detailVersion = 0;
let selectedSource, selectedItem;
let loadingList = false, crossingFeed = false;
let readWrites = Promise.resolve();
let viewMode = "unarchived";
let lastCounts, readerBookmark, readerArchive;
let refreshGeneration = 0, pendingWrites = 0, refreshing = false;
let hiddenArticleAnchor, hiddenArticleSelection;
const REFRESH_INTERVAL = 60000, PAGE_SIZE = 500;
const pendingBookmarks = new Set();
const pendingArchives = new Set();

// Reading never changes list membership. Archiving changes the Unarchived view.
function selectItem(item) {
    const previous = selectedItem;
    selectedItem = item;
    if (previous && previous !== item) {
        previous.classList.remove("selected");
    }
    item.classList.add("selected");
}
function updateItemRead(item, read) {
    item.classList.toggle("read", read);
}
function updateVisibility() {
    for (const b of sources.querySelectorAll(".source[data-feed]")) b.hidden = viewMode !== "all" && Number(b.querySelector(".count").textContent) === 0;
    for (const folder of sources.querySelectorAll("details.feed-folder")) folder.hidden = viewMode !== "all" && !Array.from(folder.querySelectorAll(".source[data-feed]")).some(b => !b.hidden);
}

function viewCount(row) {
    return viewMode === "bookmarked" ? row.bookmark_count : viewMode === "all" ? row.all_count : row.unarchived_count;
}
function viewTotal(data) {
    return viewMode === "bookmarked" ? data.total_bookmarked : viewMode === "all" ? data.total_all : data.total_unarchived;
}
function totalCountTitle(data) {
    const archived = viewCount(data.archived || {}) || 0;
    const overlap = viewCount((viewMode === "bookmarked" ? data.overlap : data.included_overlap || data.overlap) || {}) || 0;
    const included = viewMode === "bookmarked" ? archived : 0;
    const total = viewTotal(data);
    const parts = [total - included + " in subscribed feeds"];
    if (included) parts.push("+ " + included + " bookmarked from unsubscribed feeds");
    let title = parts.join(" ") + " = " + total + " total";
    if (overlap) title += " (" + (total - overlap) + " unique articles; " + overlap + " shared feed membership" + (overlap === 1 ? "" : "s") + ")";
    if (archived && viewMode !== "bookmarked") title += "; " + archived + " from unsubscribed feeds excluded";
    return title;
}
function applyCounts(data) {
    lastCounts = data;
    if (Array.isArray(data.rss_sources)) rssSources = new Set(data.rss_sources);
    const counts = new Map(data.groups.flatMap(g => g.sources.map(s => [s.id, viewCount(s)])));
    for (const b of sources.querySelectorAll('.source')) {
        const count = b.querySelector('.count');
        if (!count) continue;
        if (!b.sourceNames.length) {
            count.textContent = viewTotal(data);
            b.title = totalCountTitle(data);
        } else if (b.hasAttribute("data-feed")) count.textContent = counts.get(b.sourceNames[0]) ?? 0;
    }
    // Reveal newly nonempty feeds/folders; keep zero-count visibility deferred
    // until normal navigation so the active feed doesn't disappear mid-archive.
    for (const b of sources.querySelectorAll(".source[data-feed]"))
        if (viewMode === "all" || Number(b.querySelector(".count").textContent) > 0) b.hidden = false;
    for (const folder of sources.querySelectorAll("details.feed-folder"))
        if (Array.from(folder.querySelectorAll(".source[data-feed]")).some(b => !b.hidden)) folder.hidden = false;
}
function applyStateChange(change) {
    // Counts are already cached by the foreground list/background poll.
    // Only reconcile a successful, actual transition; shared articles
    // contribute once per subscribed feed, and once to historical-only counts.
    if (!lastCounts || change.previous === change.value) return;
    const key = change.field === "archived" ? "unarchived_count" : "count";
    const totalKey = change.field === "archived" ? "total_unarchived" : "total";
    const delta = change.value ? -1 : 1;
    const feeds = lastCounts.groups.flatMap(group => group.sources);
    const active = new Set(change.sources);
    const matching = feeds.filter(feed => active.has(feed.id));
    const adjust = (row, amount) => {
        if (row) row[key] = Math.max(0, (row[key] || 0) + amount);
    };
    matching.forEach(feed => adjust(feed, delta));
    if (matching.length) adjust(lastCounts.overlap, delta * (matching.length - 1));
    else adjust(lastCounts.archived, delta);
    const visibleFeeds = lastCounts.groups.filter(g => !g.exclude_from_all)
        .flatMap(g => g.sources).filter(feed => !feed.exclude_from_all);
    const visibleMatching = visibleFeeds.filter(feed => active.has(feed.id));
    if (lastCounts.included_overlap)
        adjust(lastCounts.included_overlap, delta * Math.max(0, visibleMatching.length - 1));
    lastCounts[totalKey] = visibleFeeds.reduce((sum, feed) => sum + (feed[key] || 0), 0);
    applyCounts(lastCounts);
}
function writeState(path, body) {
    refreshGeneration++;
    pendingWrites++;
    const job = readWrites.then(async () => {
        let data;
        if (localReader) {
            data = await readerRequest(path, body);
        } else {
            const response = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
            data = await response.json();
            if (!response.ok) throw new Error(data.error || 'HTTP ' + response.status);
        }
        if (data.state_change) applyStateChange(data.state_change);
        else applyCounts(data);
    }).finally(() => { pendingWrites--; });
    readWrites = job.catch(err => window.alert(err.message));
    return job;
}
function writeRead(body) { return writeState('/api/read', body); }

function paintBookmark(button, bookmarked) {
    button.bookmarked = Boolean(bookmarked);
    button.classList.toggle("bookmarked", button.bookmarked);
    button.setAttribute("aria-pressed", String(button.bookmarked));
    button.title = button.bookmarked ? "Remove bookmark" : "Bookmark article";
    button.setAttribute("aria-label", button.title);
}
function bookmarkButton(id, bookmarked) {
    const button = element("button", null, "bookmark-toggle");
    button.type = "button";
    button.articleId = id;
    button.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="M6 4h12v17l-6-4-6 4z"/></svg>';
    paintBookmark(button, bookmarked);
    button.disabled = pendingBookmarks.has(id);
    button.onclick = async e => {
        e.stopPropagation();
        if (pendingBookmarks.has(id)) return;
        const value = !button.bookmarked;
        pendingBookmarks.add(id);
        const controls = () => [
            ...Array.from(articles.querySelectorAll(".item")).filter(item => item.articleId === id).map(item => item.bookmarkButton),
            ...(readerBookmark?.articleId === id ? [readerBookmark] : [])
        ].filter(Boolean);
        for (const control of controls()) control.disabled = true;
        button.disabled = true;
        try {
            await writeState('/api/bookmark', {id, bookmarked: value});
            for (const item of articles.querySelectorAll(".item")) {
                if (item.articleId === id && item.bookmarkButton.bookmarked !== value && viewMode === "bookmarked" && item.inPrefix !== false)
                    offset = Math.max(0, offset + (value ? 1 : -1));
            }
            for (const control of controls()) paintBookmark(control, value);
        } catch (_) {} finally {
            pendingBookmarks.delete(id);
            for (const control of controls()) control.disabled = false;
            button.disabled = false;
        }
    };
    return button;
}

function paintArchive(button, archived) {
    button.archived = Boolean(archived);
    button.textContent = button.archived ? "Unarchive" : "Archive";
    button.title = button.archived ? "Return article to Unarchived" : "Archive article (Delete / Backspace)";
    button.disabled = pendingArchives.has(button.articleId);
}
function paintArchivedRow(item, archived) {
    item.archived = Boolean(archived);
    item.classList.toggle("archived", item.archived);
    item.archiveLabel.hidden = !item.archived;
}
async function archiveArticle(id, archived) {
    if (pendingArchives.has(id)) return;
    pendingArchives.add(id);
    const control = () => readerArchive?.articleId === id ? readerArchive : null;
    if (control()) control().disabled = true;
    try {
        await writeState("/api/archive", {id, archived});
        if (control()) paintArchive(control(), archived);
        const rows = Array.from(articles.querySelectorAll(".item"));
        const item = rows.find(row => row.articleId === id);
        if (!item) return;
        const changed = item.archived !== archived;
        paintArchivedRow(item, archived);
        if (viewMode !== "unarchived" || !changed || !archived) return;
        if (item.inPrefix !== false) offset = Math.max(0, offset - 1);
        const index = rows.indexOf(item);
        const wasSelected = item === selectedItem;
        item.remove();
        if (!wasSelected) return;
        selectedItem = null;
        const next = rows[index + 1] || rows[index - 1];
        if (next) {
            selectItem(next);
            if (!mobile || deck.dataset.pane === "reader")
                loadDetail(next.articleId, false);
            next.scrollIntoView?.({block: "nearest", inline: "nearest"});
        } else {
            // Reload the current feed first: there may be another page or
            // a newly arrived article. Only cross feeds after a confirmed
            // empty response, never after an error or intervening navigation.
            const pending = loadList();
            const version = listVersion;
            const first = await pending;
            if (first === null && version === listVersion && viewMode === "unarchived") {
                const next = await advanceFeed(false, true);
                if (mobile && !next && deck.dataset.pane === "reader" && !selectedItem)
                    showMobilePane("articles");
            }
        }
    } catch (_) {} finally {
        pendingArchives.delete(id);
        if (control()) control().disabled = false;
    }
}

async function markSourcesRead(names) {
    await writeRead({action: "all", sources: names, view: viewMode});
    let refreshDetail = false;
    for (const item of articles.querySelectorAll(".item")) {
        if (names.length && !item.articleSources.some(name => names.includes(name))) continue;
        if (item === selectedItem && !item.classList.contains("read")) refreshDetail = true;
        updateItemRead(item, true);
    }
    // Refresh the read toggle without rebuilding or filtering the list.
    if (refreshDetail) await loadDetail(selectedItem.articleId, false);
}

async function archiveAll(id, folder) {
    const version = listVersion;
    await writeState("/api/archive", {action: "all", [folder ? "folder_id" : "source_id"]: id});
    // Reload the authoritative prefix: affected rows may also be shared with
    // other sources, and the old pagination offset is no longer valid.
    if (version === listVersion) await loadList();
}

let sections = [], rssSources = new Set(), sourceMenu, sourceSubmenu, sourceSubmenuTrigger;
function closeSourceSubmenu() {
    sourceSubmenu?.remove();
    sourceSubmenu = null;
    sourceSubmenuTrigger?.setAttribute("aria-expanded", "false");
    sourceSubmenuTrigger = null;
}
function closeSourceMenu() {
    closeSourceSubmenu();
    sourceMenu?.remove();
    sourceMenu = null;
}
function openSourceSubmenu(trigger, options, focus = false) {
    if (sourceSubmenuTrigger === trigger) {
        if (focus) sourceSubmenu.querySelector("button")?.focus();
        return;
    }
    closeSourceSubmenu();
    sourceSubmenu = options;
    sourceSubmenuTrigger = trigger;
    trigger.setAttribute("aria-expanded", "true");
    document.body.append(options);
    const rect = trigger.getBoundingClientRect();
    const right = rect.right - 1;
    const left = right + options.offsetWidth <= innerWidth ? right : rect.left - options.offsetWidth + 1;
    options.style.left = Math.max(0, Math.min(left, innerWidth - options.offsetWidth)) + "px";
    options.style.top = Math.max(0, Math.min(rect.top, innerHeight - options.offsetHeight)) + "px";
    if (focus) options.querySelector("button")?.focus();
}
async function showSourceRSS(id) {
    closeSourceMenu();
    try {
        const data = await api("/api/source-rss?id=" + encodeURIComponent(id));
        const dialog = element("dialog", null, "rss-url-dialog");
        dialog.append(element("h2", data.name + " — RSS source URL" + (data.urls.length === 1 ? "" : "s")));
        const urls = element("textarea");
        urls.readOnly = true;
        urls.rows = Math.min(8, Math.max(2, data.urls.length));
        urls.value = data.urls.join("\n");
        urls.setAttribute("aria-label", "Configured RSS source URLs");
        const close = element("button", "Close");
        close.onclick = () => dialog.close();
        dialog.addEventListener("close", () => dialog.remove(), {once: true});
        dialog.append(urls, close);
        document.body.append(dialog);
        dialog.showModal();
        urls.focus();
        urls.select();
    } catch (err) { window.alert(err.message); }
}
document.addEventListener('click', closeSourceMenu);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeSourceMenu(); });
function showSourceMenu(e, id, currentSection, folderNames = null, folderName = null) {
    e.preventDefault();
    closeSourceMenu();
    const menu = element('div', null, 'source-menu');
    sourceMenu = menu;
    const label = folderNames ? folderName : sourceLabels.get(id) || String(id);
    async function change(action, section, newName) {
        closeSourceMenu();
        try {
            const response = await fetch('/api/source-action', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id, action, section, new_name: newName})});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || 'HTTP ' + response.status);
            await loadSources(null, true);
        } catch (err) { window.alert(err.message); }
    }
    const item = folderNames ? lastCounts?.groups.find(g => g.id === id)
        : lastCounts?.groups.flatMap(g => g.sources).find(s => s.id === id);
    const excluded = Boolean(item?.exclude_from_all);
    const exclude = element("button", (excluded ? "✓ " : "☐ ") + "Exclude from all");
    exclude.setAttribute("role", "menuitemcheckbox");
    exclude.setAttribute("aria-checked", String(excluded));
    exclude.onclick = () => change((excluded ? "include" : "exclude") + (folderNames ? "-folder" : ""));
    if (!localReader) menu.append(exclude);
    const mark = element("button", "Archive all");
    mark.onclick = async () => {
        closeSourceMenu();
        try { await archiveAll(id, Boolean(folderNames)); } catch (_) {}
    };
    if (!folderNames || folderNames.length) menu.append(mark);
    const rename = element("button", "Rename…");
    rename.onclick = () => {
        const value = window.prompt(folderNames ? "New folder name:" : "New source name:", label);
        if (value !== null && value.trim() && value.trim() !== label)
            return change(folderNames ? "rename-folder" : "rename", undefined, value.trim());
    };
    if (!localReader) menu.append(rename);
    if (!folderNames) {
        const move = element("button", "Move to section ›", "submenu-trigger");
        move.setAttribute("aria-haspopup", "true");
        move.setAttribute("aria-expanded", "false");
        const submenu = element("div", null, "source-menu source-submenu");
        for (const section of sections.filter(s => s !== currentSection)) {
            const b = element("button", section);
            b.onclick = () => change("move", section);
            submenu.append(b);
        }
        const create = element("button", "New section…");
        create.onclick = () => {
            const name = window.prompt("Section name:");
            if (name?.trim()) return change("move", name.trim());
        };
        submenu.append(create);
        move.onmouseenter = () => openSourceSubmenu(move, submenu);
        move.onclick = e => {
            e.stopPropagation();
            openSourceSubmenu(move, submenu, e.detail === 0);
        };
        move.onkeydown = e => {
            if (e.key === "ArrowRight") {
                e.preventDefault();
                e.stopPropagation();
                openSourceSubmenu(move, submenu, true);
            }
        };
        submenu.onkeydown = e => {
            if (e.key === "ArrowLeft") {
                e.preventDefault();
                e.stopPropagation();
                closeSourceSubmenu();
                move.focus();
            }
        };
        if (!localReader) menu.append(move);
        if (rssSources.has(id)) {
            const rss = element("button", "Show RSS URL…");
            rss.onclick = () => showSourceRSS(id);
            rss.onmouseenter = closeSourceSubmenu;
            menu.append(rss);
        }
    }
    const del = element('button', folderNames ? 'Delete folder' : 'Delete feed');
    del.onclick = () => { if (window.confirm(folderNames ? 'Delete folder ' + label + ' and all its feeds? Downloaded articles will be kept.' : 'Remove subscription to ' + label + '? Downloaded articles will be kept.')) change(folderNames ? 'delete-folder' : 'delete'); };
    if (!localReader) menu.append(del);
    mark.onmouseenter = rename.onmouseenter = del.onmouseenter = closeSourceSubmenu;
    document.body.append(menu);
    menu.style.left = Math.max(0, Math.min(e.clientX, innerWidth - menu.offsetWidth)) + 'px';
    menu.style.top = Math.max(0, Math.min(e.clientY, innerHeight - menu.offsetHeight)) + 'px';
}

function sourceMenuButton(label, open) {
    const button = element("button", "⋯", "source-actions");
    button.setAttribute("aria-label", "Actions for " + label);
    button.onclick = e => {
        e.stopPropagation();
        const anchor = button.getBoundingClientRect();
        open({clientX: anchor.left, clientY: anchor.bottom, preventDefault() {}});
    };
    return button;
}

function sourceButton(label, count, names) {
    const b = element("button", null, "source");
    b.append(element("span", label, "source-label"), element("span", count, "count"));
    b.sourceNames = names;
    b.onclick = () => {
        const pending = selectSource(b);
        showMobilePane("articles");
        return pending;
    };
    return b;
}
function selectSource(button, markFirst = false) {
    selectedSource?.classList.remove("selected");
    selectedSource = button;
    button.classList.add("selected");
    filter = button.sourceNames;
    if (mobile) showMobilePane(deck.dataset.pane, false);
    return loadList(false, markFirst);
}
let adding = false;
function chooseFeed(feeds, warnings) {
    return new Promise(resolve => {
        const dialog = element("dialog", null, "feed-discovery");
        dialog.append(element("h2", "Choose an RSS feed"));
        for (const warning of warnings) dialog.append(element("div", warning, "meta"));
        for (const feed of feeds) {
            const b = element("button", null, "feed-result");
            b.append(element("span", feed.title), element("span", feed.url, "meta"),
                     element("span", feed.origin, "meta"));
            b.onclick = () => { dialog.close(); resolve(feed); };
            dialog.append(b);
        }
        const cancel = element("button", "Cancel", "feed-cancel");
        cancel.onclick = () => dialog.close();
        dialog.append(cancel);
        dialog.addEventListener("close", () => { dialog.remove(); resolve(null); }, {once: true});
        document.body.append(dialog);
        dialog.showModal();
    });
}

function readerWidthControl() {
    const label = element("label", "Reader width", "reader-width");
    const input = element("input");
    input.type = "number";
    input.min = "25";
    input.max = "100";
    input.required = true;
    input.setAttribute("aria-label", "Reader width (%)");
    label.append(input, element("span", "%"));

    const key = "deck-reader-width";
    let savedWidth = "100";
    try { input.value = localStorage.getItem(key) || "100"; } catch (_) {}
    if (input.value && input.checkValidity()) savedWidth = input.value;
    input.value = savedWidth;
    const apply = () => reader.style.setProperty("--reader-width", input.valueAsNumber + "%");
    if (savedWidth !== "100") apply();
    input.onchange = () => {
        if (!input.checkValidity()) {
            input.value = savedWidth;
            return;
        }
        savedWidth = input.value;
        apply();
        try { localStorage.setItem(key, savedWidth); } catch (_) {}
    };
    return label;
}

function addSourceControl() {
    const box = element("div", null, "add-source");
    const button = element("button", "+", "source-add-button");
    button.title = "Add RSS source";
    button.setAttribute("aria-label", "Add RSS source");
    button.onclick = () => {
        if (adding) return;
        const query = window.prompt("RSS feed URL, website URL or publication name:");
        if (!query || !query.trim()) return;
        adding = true;
        button.disabled = true;
        box.querySelector(".meta")?.remove();
        const status = element("div", "Discovering feeds…", "meta");
        box.append(status);
        (async () => {
            try {
                const discovery = await fetch("/api/discover", {
                    method: "POST", headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({query: query.trim()})
                });
                const found = await discovery.json();
                if (!discovery.ok) throw new Error(found.error || "HTTP " + discovery.status);
                let feed;
                if (found.feeds.length === 1 && found.feeds[0].origin === "Direct feed") {
                    feed = found.feeds[0];
                } else if (found.feeds.length) {
                    feed = await chooseFeed(found.feeds, found.warnings);
                } else {
                    status.textContent = "No verified feeds found" + (found.warnings.length ? " — " + found.warnings.join(", ") : "");
                    if (/^https?:\/\//i.test(query.trim()) &&
                        window.confirm(status.textContent + ". Add the supplied URL without verification?")) {
                        feed = {url: query.trim(), title: ""};
                    }
                }
                if (!feed) return;
                const name = window.prompt("Source name (optional):", feed.title.trim().slice(0, 100));
                if (name === null) return;
                status.textContent = "Adding source…";
                const response = await fetch("/api/sources", {
                    method: "POST", headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({url: feed.url, name})
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "HTTP " + response.status);
                status.textContent = "Indexing " + result.name + "…";
                await loadSources(result.id);
                let indexed = false;
                while (true) {
                    await new Promise(resolve => setTimeout(resolve, 1500));
                    const job = await api("/api/source-job?id=" + encodeURIComponent(result.id));
                    if (job.status === "indexing" || job.status === "downloading") {
                        status.textContent = job.status === "indexing" ? "Indexing…" : "Downloading (" + job.indexed + " indexed)…";
                        if (job.status === "downloading" && !indexed) {
                            indexed = true;
                            await loadSources(null, filter.length === 1 && filter[0] === result.id);
                        }
                        continue;
                    }
                    await loadSources(null, filter.length === 1 && filter[0] === result.id);
                    status.textContent = job.status === "complete" ? "Import finished" : "";
                    if (job.status === "failed") window.alert(job.error);
                    else if (job.status === "unknown") window.alert("Source saved; import status unavailable.");
                    break;
                }
            } catch (err) {
                status.textContent = err.message;
            } finally {
                if (status.textContent === "Discovering feeds…") status.remove();
                adding = false;
                button.disabled = false;
            }
        })();
    };
    const toolbar = element("div", null, "source-toolbar");
    const menu = element("details", null, "opml-menu");
    const toggle = element("summary", "☰");
    toggle.title = "Subscription menu";
    toggle.setAttribute("aria-label", "Subscription menu");
    const options = element("div", null, "opml-options");
    const importButton = element("button", "Import OPML…");
    const exportLink = element("a", "Export OPML");
    exportLink.href = "/api/opml";
    exportLink.download = "deck.opml";
    exportLink.onclick = e => {
        menu.open = false;
        if (androidPort) {
            e.preventDefault();
            androidAction({action: "opml"});
        }
    };
    const input = element("input");
    input.type = "file";
    input.accept = ".opml,.xml,text/xml,application/xml";
    input.hidden = true;
    importButton.onclick = () => { menu.open = false; input.click(); };
    input.onchange = async () => {
        const file = input.files[0];
        input.value = "";
        if (!file) return;
        if (file.size > 1024 * 1024) return window.alert("OPML file is too large (maximum 1 MiB)");
        try {
            const response = await fetch("/api/opml", {method: "POST",
                headers: {"Content-Type": "application/json"}, body: JSON.stringify({xml: await file.text()})});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "HTTP " + response.status);
            await loadSources(null, true);
            window.alert("Added " + result.added + " feeds; skipped " + result.duplicates +
                " duplicates and " + result.invalid + " invalid URLs. New feeds will be indexed on the next scheduled run.");
        } catch (err) { window.alert(err.message); }
    };
    const markAll = element("button", "Mark section as read");
    markAll.onclick = async () => {
        menu.open = false;
        if (!window.confirm("Mark all currently downloaded articles in this section as read?")) return;
        try { await markSourcesRead([...filter]); } catch (_) {}
    };
    const viewMenu = element("details", null, "view-menu");
    const viewToggle = element("summary", "View");
    viewToggle.title = "Article view";
    const viewOptions = element("div", null, "opml-options");
    const choices = [];
    for (const [value, label] of [["all", "All"], ["unarchived", "Unarchived"], ["bookmarked", "Bookmarked"]]) {
        const choice = element("button", label);
        choices.push([choice, value]);
        choice.setAttribute("aria-pressed", String(viewMode === value));
        choice.onclick = async () => {
            viewMenu.open = false;
            await readWrites;
            if (viewMode === value) return;
            viewMode = value;
            for (const [control, mode] of choices) control.setAttribute("aria-pressed", String(mode === value));
            if (lastCounts) applyCounts(lastCounts);
            await loadList();
        };
        viewOptions.append(choice);
    }
    viewMenu.append(viewToggle, viewOptions);
    const healthButton = element("button", "Source Health…");
    healthButton.onclick = () => { menu.open = false; showSourceHealth(); };
    if (localReader) options.append(markAll, readerWidthControl());
    else options.append(importButton, exportLink, markAll, healthButton, readerWidthControl());
    menu.append(toggle, options);
    if (localReader) toolbar.append(viewMenu, menu);
    else toolbar.append(button, viewMenu, menu, input);
    box.append(toolbar);
    document.addEventListener("click", e => {
        if (!menu.contains(e.target)) menu.open = false;
        if (!viewMenu.contains(e.target)) viewMenu.open = false;
    });
    return box;
}
async function showSourceHealth() {
    const dialog = element("dialog", null, "source-health");
    const heading = element("h2", "Source health");
    const close = element("button", "Close");
    close.onclick = () => dialog.close();
    const controls = element("div", null, "health-controls");
    const filter = element("input");
    filter.placeholder = "Filter sources or errors";
    filter.setAttribute("aria-label", "Filter source health");
    const problems = element("input");
    problems.type = "checkbox";
    problems.checked = true;
    const label = element("label", " Problems only");
    label.prepend(problems);
    const refresh = element("button", "Refresh");
    controls.append(filter, label, refresh, close);
    const body = element("div", "Loading…", "health-body");
    dialog.append(heading, controls, body);
    dialog.addEventListener("close", () => dialog.remove(), {once: true});
    document.body.append(dialog);
    dialog.showModal();
    let rows = [], sorted = "name", direction = 1;
    const deleting = new Set(), deleted = new Set();
    const columns = [
        ["name", "Source"], ["diagnosis", "Diagnosis"], ["total", "Indexed"],
        ["succeeded", "Available"], ["queue", "Queued"], ["retry", "Retry"],
        ["failed", "Failed"], ["parse_failed", "Parse failed"], ["index", "Indexer / feeds"],
        ["errors", "Download errors"]
    ];
    const value = (r, k) => k === "queue" ? (r.counts.pending || 0) + (r.counts.downloading || 0) :
        k === "index" ? r.index.status : k === "errors" ? r.errors.map(e => e.error).join(", ") :
        ["succeeded", "retry", "failed", "parse_failed"].includes(k) ? r.counts[k] || 0 : r[k];
    function render() {
        const table = element("table");
        const head = element("thead"), header = element("tr");
        for (const [key, title] of columns) {
            const th = element("th");
            const button = element("button", title + (sorted === key ? (direction === 1 ? " ↑" : " ↓") : ""));
            button.onclick = () => { direction = sorted === key ? -direction : 1; sorted = key; render(); };
            th.append(button); header.append(th);
        }
        head.append(header); table.append(head);
        const tbody = element("tbody");
        const q = filter.value.toLowerCase();
        const visible = rows.filter(r => !deleted.has(r.id) && (!problems.checked || r.diagnosis !== "Available" || r.index.status !== "succeeded")
            && JSON.stringify(r).toLowerCase().includes(q));
        visible.sort((a, b) => {
            const x = value(a, sorted), y = value(b, sorted);
            return direction * (typeof x === "number" ? x-y : String(x).localeCompare(String(y)));
        });
        for (const r of visible) {
            const tr = element("tr");
            for (const [key] of columns) {
                const td = element("td");
                if (key === "index") {
                    td.append(element("div", r.index.status + (r.index.error ? ": " + r.index.error : "")));
                    td.append(element("div", "Attempt: " + (dateLabel(r.index.last_attempt) || "unknown"), "meta"));
                    td.append(element("div", "Success: " + (dateLabel(r.index.last_success) || "unknown"), "meta"));
                    for (const feed of r.feeds) {
                        const detail = element("details");
                        detail.append(element("summary", feed.status + (feed.http_status ? " · HTTP " + feed.http_status : "") +
                            (feed.received != null ? " · " + feed.received + " received / " + feed.accepted + " accepted" : "") +
                            (feed.error ? " · " + feed.error : "")));
                        detail.append(element("div", feed.url, "meta"),
                            element("div", "Attempt: " + (dateLabel(feed.last_attempt) || "unknown"), "meta"),
                            element("div", "Success: " + (dateLabel(feed.last_success) || "unknown"), "meta"));
                        td.append(detail);
                    }
                } else if (key === "errors") {
                    for (const e of r.errors) td.append(element("div", e.count + " × " + e.error + " (" + e.status + ")"));
                    if (r.last_download_attempt) td.append(element("div", "Last attempt: " + dateLabel(r.last_download_attempt), "meta"));
                } else {
                    td.textContent = value(r, key);
                    if (key === "name") {
                        const remove = element("button", "Delete", "health-delete");
                        remove.setAttribute("aria-label", "Delete feed " + r.name);
                        remove.disabled = deleting.has(r.id);
                        remove.onclick = async () => {
                            if (deleting.has(r.id) || deleted.has(r.id) ||
                                !window.confirm("Remove subscription to " + r.name + "? Downloaded articles will be kept.")) return;
                            deleting.add(r.id);
                            render();
                            try {
                                const response = await fetch("/api/source-action", {method: "POST",
                                    headers: {"Content-Type": "application/json"},
                                    body: JSON.stringify({id: r.id, action: "delete"})});
                                const result = await response.json();
                                if (!response.ok) throw new Error(result.error || "HTTP " + response.status);
                                deleted.add(r.id);
                                rows = rows.filter(row => row.id !== r.id);
                                await loadSources(null, true);
                            } catch (err) {
                                window.alert(err.message);
                            } finally {
                                deleting.delete(r.id);
                                render();
                            }
                        };
                        td.append(element("div", r.folder, "meta"), remove);
                    }
                }
                tr.append(td);
            }
            tbody.append(tr);
        }
        table.append(tbody);
        body.replaceChildren(element("div", visible.length + " / " + rows.filter(r => !deleted.has(r.id)).length + " sources", "meta"), table);
    }
    async function load() {
        refresh.disabled = true;
        try { rows = await api("/api/source-health"); render(); }
        catch (err) { body.textContent = err.message; }
        finally { refresh.disabled = false; }
    }
    filter.oninput = problems.onchange = render;
    refresh.onclick = load;
    await load();
}
async function loadSources(selectName = null, reload = false) {
    if (localReader && !androidPort) return;
    refreshGeneration++;
    try {
        const data = await api("/api/sources");
        refreshGeneration++;
        sections = data.sections;
        rssSources = new Set(data.rss_sources || []);
        sourceLabels = new Map(Object.entries(data.source_names).map(([id, name]) => [Number(id), name]));
        lastCounts = data;
        const all = sourceButton("All articles", viewTotal(data), []);
        all.title = totalCountTitle(data);
        const control = sources.querySelector(".add-source") || addSourceControl();
        const previous = [...filter];
        const previousFolder = selectedSource?.folderId;
        sources.replaceChildren(control, all);
        let preferred = all;
        for (const group of data.groups) {
            const folder = element("details", null, "feed-folder");
            folder.open = true;
            const summary = element("summary", group.name);
            const names = group.sources.map(s => s.id);
            summary.oncontextmenu = e => showSourceMenu(e, group.id, null, names, group.name);
            folder.append(summary);
            if (mobile && group.id != null) {
                folder.classList.add("has-actions");
                folder.append(sourceMenuButton(group.name, summary.oncontextmenu));
            }
            const groupButton = sourceButton("All " + group.name.toLowerCase(), "", names);
            groupButton.folderId = group.id;
            groupButton.oncontextmenu = e => showSourceMenu(e, group.id, null, names, group.name);
            if (names.length) folder.append(groupButton);
            if (names.length && !selectName && previousFolder === group.id) preferred = groupButton;
            for (const s of group.sources) {
                const b = sourceButton(s.name, viewCount(s), [s.id]);
                b.dataset.feed = "";
                b.oncontextmenu = e => showSourceMenu(e, s.id, group.name);
                if (mobile) {
                    const row = element("div", null, "source-row");
                    row.append(b, sourceMenuButton(s.name, b.oncontextmenu));
                    folder.append(row);
                } else folder.append(b);
                if (s.id === selectName || (!selectName && !previousFolder && previous.length === 1 && previous[0] === s.id)) preferred = b;
            }
            sources.append(folder);
        }
        updateVisibility();
        if (mobile && (selectName || reload || !selectedSource)) {
            if (selectName) showMobilePane("articles");
            if (!selectedSource && !selectName && !reload) {
                selectedSource = preferred;
                preferred.classList.add("selected");
            } else await selectSource(preferred);
        } else if (selectName || reload || !selectedSource) preferred.click();
        else {
            selectedSource = preferred;
            selectedSource.classList.add("selected");
        }
    } catch (err) {
        if (!sources.querySelector(".add-source")) {
            message(sources, "Cannot load sources: " + err.message);
            if (!mobile) loadList();
        } else { throw err; }
    }
}
function articleRow(a) {
    const b = element("div", null, "item");
    const open = element("button", null, "item-open");
    open.append(element("span", a.title, "item-title"), element("span", metadata(a), "meta"));
    b.archiveLabel = element("span", "Archived", "archived-label");
    open.append(b.archiveLabel);
    paintArchivedRow(b, a.archived);
    b.bookmarkButton = bookmarkButton(a.id, a.bookmarked);
    if (mobile) {
        const cue = element("span", "Archive", "swipe-cue");
        cue.setAttribute("aria-hidden", "true");
        b.swipeContent = element("div", null, "swipe-content");
        b.swipeContent.append(open, b.bookmarkButton);
        b.append(cue, b.swipeContent);
    } else {
        b.append(open, b.bookmarkButton);
    }
    b.classList.toggle("read", a.read);
    b.articleId = a.id;
    b.articleSources = a.sources;
    b.sortKey = [a.sort_time ?? -Infinity, a.sort_inserted ?? -Infinity, a.id];
    b.inPrefix = true;
    b.onclick = () => {
        selectItem(b);
        showMobilePane("reader");
        loadDetail(a.id, true);
    };
    return b;
}
function moreButton() {
    const more = element("button", "Load more", "more");
    more.onclick = () => { more.remove(); loadList(true); };
    return more;
}
function compareRows(a, b) {
    for (let i = 0; i < a.sortKey.length; i++) {
        if (a.sortKey[i] > b.sortKey[i]) return -1;
        if (a.sortKey[i] < b.sortKey[i]) return 1;
    }
    return 0;
}
// Preserve the first visible article's exact viewport offset (including a
// partially clipped row). Keep other visible rows as fallbacks if one is removed
// while the mobile list is hidden behind the reader.
function captureArticleAnchor() {
    if (!articles.clientHeight) return null;
    const top = articles.getBoundingClientRect().top + articles.clientTop;
    const bottom = top + articles.clientHeight;
    const anchors = [];
    for (const row of articles.querySelectorAll(".item")) {
        const rect = row.getBoundingClientRect();
        if (!row.hidden && rect.bottom > top && rect.top < bottom)
            anchors.push({id: row.articleId, offset: rect.top - top});
    }
    return anchors.length ? anchors : null;
}
function restoreArticleAnchor(anchors) {
    if (!anchors || !articles.clientHeight) return false;
    const rows = new Map(Array.from(articles.querySelectorAll(".item"), row => [row.articleId, row]));
    const anchor = anchors.find(a => rows.has(a.id) && !rows.get(a.id).hidden);
    if (!anchor) return false;
    const top = articles.getBoundingClientRect().top + articles.clientTop;
    const scroll = Math.max(0, articles.scrollTop +
        rows.get(anchor.id).getBoundingClientRect().top - top - anchor.offset);
    // A short list may not have enough scroll range to keep its former first
    // row in place. Supply just enough trailing space to prevent clamping.
    const end = articles.lastElementChild.getBoundingClientRect().bottom - top + articles.scrollTop;
    const padding = scroll > 0 ? Math.max(0, Math.ceil(scroll + articles.clientHeight - end)) : 0;
    articles.style.paddingBottom = padding ? padding + "px" : "";
    articles.scrollTop = scroll;
    return true;
}
async function refreshArticles() {
    if (refreshing || loadingList || crossingFeed || pendingWrites || !lastCounts) return;
    const generation = refreshGeneration;
    refreshing = true;
    try {
        const rows = Array.from(articles.querySelectorAll(".item"));
        const query = new URLSearchParams({view: viewMode,
            limit: String(Math.min(100000, Math.max(PAGE_SIZE, rows.length)))});
        for (const name of filter) query.append("source", name);
        const options = typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
            ? {signal: AbortSignal.timeout(45000)} : undefined;
        const data = await api("/api/refresh?" + query, options);
        // Never apply a response for a superseded list or a concurrent mutation.
        if (generation !== refreshGeneration || loadingList || crossingFeed || pendingWrites) return;
        // Capture at response time, not request time: the user may have scrolled
        // while Atlas was responding. A hidden mobile pane is restored on return.
        const anchor = captureArticleAnchor();
        applyCounts(data.counts);
        const known = new Map(rows.map(row => [row.articleId, row]));
        // Keep existing DOM nodes, including the selected and displaced rows.
        // Insert new rows in download-time order with the existing tie-breakers.
        const incoming = data.articles.map(a => {
            const row = known.get(a.id);
            if (!row) return articleRow(a);
            updateItemRead(row, a.read);
            paintArchivedRow(row, a.archived);
            if (readerArchive?.articleId === a.id) paintArchive(readerArchive, a.archived);
            return row;
        });
        const boundary = incoming.at(-1);
        for (const row of rows) row.inPrefix = !data.more || (boundary && compareRows(row, boundary) <= 0);
        let more = articles.querySelector(".more");
        if (incoming.length && !rows.length) {
            articles.replaceChildren();
            more = null;
        }
        for (const row of incoming) {
            row.inPrefix = true;
            if (known.has(row.articleId)) continue;
            const index = rows.findIndex(existing => compareRows(row, existing) < 0);
            if (index < 0) {
                articles.insertBefore(row, more || null);
                rows.push(row);
            } else {
                articles.insertBefore(row, rows[index]);
                rows.splice(index, 0, row);
            }
            known.set(row.articleId, row);
        }
        // The next request starts after the authoritative prefix, not the total
        // visible rows (which may include displaced rows).
        offset = data.articles.length;
        if (data.more && !more) articles.append(moreButton());
        else if (!data.more && more) more.remove();
        restoreArticleAnchor(anchor);
        if (!selectedItem && incoming.length) {
            selectItem(incoming[0]);
            if (!mobile || deck.dataset.pane === "reader")
                loadDetail(incoming[0].articleId, false);
        }
    } catch (_) {
        // A transient DB/network failure must not clear the currently open article.
        // The next timer tick retries automatically.
    } finally {
        refreshing = false;
    }
}
async function loadList(append = false, markFirst = false) {
    refreshGeneration++;
    if (!append) {
        listVersion++;
        detailVersion++;
        offset = 0;
        selectedItem = null;
        readerArchive = null;
        readerBookmark = null;
        hiddenArticleAnchor = null;
        hiddenArticleSelection = null;
        message(articles, "Loading articles…");
        message(reader, "Select an article.");
        articles.style.paddingBottom = "";
        articles.scrollTop = 0;
    }
    const version = listVersion;
    loadingList = true;
    await readWrites;
    if (version !== listVersion) return;
    if (!append) updateVisibility();
    const query = new URLSearchParams({offset: String(offset), view: viewMode});
    for (const name of filter) query.append("source", name);
    try {
        const data = await api("/api/articles?" + query);
        if (version !== listVersion) return;
        if (!append) articles.replaceChildren();
        if (!data.articles.length && !append) {
            message(articles, "No articles.");
            return null;
        }
        let first;
        const existing = new Map(Array.from(articles.querySelectorAll(".item"), row => [row.articleId, row]));
        for (const a of data.articles) {
            // A background refresh may retain rows outside the reloaded prefix.
            if (existing.has(a.id)) {
                existing.get(a.id).inPrefix = true;
                continue;
            }
            const b = articleRow(a);
            const following = append && a.sort_time !== undefined
                ? Array.from(existing.values()).find(row => compareRows(b, row) < 0) : null;
            if (following) articles.insertBefore(b, following);
            else articles.append(b);
            first ||= b;
        }
        offset += data.articles.length;
        if (data.more) articles.append(moreButton());
        if (!append && first) {
            selectItem(first);
            if (!mobile || deck.dataset.pane === "reader")
                loadDetail(first.articleId, markFirst);
        }
        return first || null;
    } catch (err) {
        if (version !== listVersion) return;
        if (!append) message(articles, "Cannot load articles: " + err.message);
        else {
            const retry = element("button", "Load failed — retry", "more");
            retry.onclick = () => { retry.remove(); loadList(true); };
            articles.append(retry);
        }
    } finally {
        if (version === listVersion) loadingList = false;
    }
}
function imageUnavailable(image) {
    const placeholder = element("span", null, "image-unavailable");
    const src = image.currentSrc || image.src;
    const alt = image.alt.trim();
    placeholder.append(document.createTextNode("Image unavailable" + (alt ? ": " + alt : "")));
    if (image.closest("a")) {
        // Preserve an existing image link without nesting another anchor.
        placeholder.append(document.createTextNode(" — open link ↗"));
    } else if (src) {
        const link = element("a", "open image ↗");
        link.href = src;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        placeholder.append(document.createTextNode(" — "), link);
    }
    placeholder.title = src;
    image.replaceWith(placeholder);
}
function observeArticleImages(content) {
    // Image error events do not bubble. Capture them before inserting HTML.
    content.addEventListener("error", e => {
        if (e.target.tagName === "IMG" && content.contains(e.target)) imageUnavailable(e.target);
    }, true);
}
function checkArticleImages(content) {
    // Cached failures may already be complete when the article is attached.
    for (const image of content.querySelectorAll("img")) {
        if (image.complete && image.naturalWidth === 0) imageUnavailable(image);
    }
}
function defaultPDFPaper(language = typeof navigator === "undefined" ? "" : navigator.language) {
    // Browsers expose locale but not the selected printer/default paper.
    try {
        const region = new Intl.Locale(language).maximize().region;
        return ["US", "CA", "MX", "PH"].includes(region) ? "Letter" : "A4";
    } catch (_) { return "A4"; }
}
function exportControls(article) {
    const toolbar = element("div", null, "article-export");
    const print = element("button", "Print", "export-button");
    print.type = "button";
    print.title = "Print article";
    print.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9V3h12v6M6 18H3V9h18v9h-3M6 14h12v7H6z"/><path d="M17 11h1"/></svg> Print';
    print.onclick = async () => {
        // Native print dialog owns the printer and its paper-size preference.
        // Give formerly lazy images a chance to load before opening it.
        const images = Array.from(reader.querySelectorAll(".content img"));
        for (const image of images) image.loading = "eager";
        print.disabled = true;
        try {
            if (images.length) await Promise.race([
                Promise.allSettled(images.map(image => image.decode?.())),
                new Promise(resolve => setTimeout(resolve, 5000))
            ]);
            if (reader.contains(toolbar)) {
                if (androidPort) androidAction({action: "print", title: article.title});
                else window.print();
            }
        } finally { print.disabled = false; }
    };
    const save = element("button", "Save", "export-button");
    save.type = "button";
    save.title = "Save article as PDF";
    save.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5"/></svg> Save';
    const paper = element("select", null, "pdf-paper");
    paper.setAttribute("aria-label", "PDF paper size");
    paper.title = "PDF paper size (Print uses the browser print dialog)";
    const automatic = defaultPDFPaper();
    for (const [value, label] of [["auto", "Auto (" + automatic + ")"], ["Letter", "Letter"], ["A4", "A4"]]) {
        const option = element("option", label);
        option.value = value;
        paper.append(option);
    }
    let preference = "auto";
    try { preference = localStorage.getItem("deck-pdf-paper") || "auto"; } catch (_) {}
    paper.value = ["auto", "Letter", "A4"].includes(preference) ? preference : "auto";
    paper.onchange = () => { try { localStorage.setItem("deck-pdf-paper", paper.value); } catch (_) {} };
    save.onclick = async () => {
        const paperSize = paper.value === "auto" ? automatic : paper.value;
        if (androidPort) {
            androidAction({action: "pdf", id: article.id, title: article.title, paper: paperSize});
            return;
        }
        save.disabled = true;
        try {
            const response = await fetch("/api/pdf", {method:"POST",
                headers:{"Content-Type":"application/json"},
                body:JSON.stringify({id:article.id, paper:paperSize})});
            if (!response.ok) {
                const result = await response.json();
                throw new Error(result.error || "HTTP " + response.status);
            }
            const blob = await response.blob();
            const url = URL.createObjectURL(blob);
            const link = element("a");
            link.href = url;
            link.download = (article.title.replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").slice(0,120).trim() || "Article") + ".pdf";
            document.body.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 30000);
        } catch (err) { window.alert("Cannot save PDF: " + err.message); }
        finally { save.disabled = false; }
    };
    if (localReader) toolbar.append(print);
    else toolbar.append(print, save, paper);
    return toolbar;
}

async function loadDetail(id, mark = false) {
    const version = ++detailVersion;
    readerArchive = null;
    readerBookmark = null;
    message(reader, "Loading article…");
    reader.scrollTop = 0;
    try {
        await readWrites;
        if (version !== detailVersion) return;
        const rowBookmark = selectedItem?.articleId === id ? selectedItem.bookmarkButton : null;
        const previousBookmark = rowBookmark?.bookmarked;
        const a = await api("/api/articles/" + encodeURIComponent(id));
        if (version !== detailVersion) return;
        const page = element("article", null, "reader-inner");
        page.append(element("h1", a.title));
        const meta = element("div", metadata(a), "meta");
        if (a.url) {
            const link = element("a", "Open original ↗");
            link.href = a.url;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            meta.append(document.createTextNode(" · "), link);
        }
        let isRead = a.read;
        const toggle = element("button", isRead ? "Mark unread" : "Mark read", "read-toggle");
        async function setRead(value) {
            toggle.disabled = true;
            try {
                await writeRead({id, read: value});
                isRead = value;
                toggle.textContent = value ? "Mark unread" : "Mark read";
                for (const item of articles.querySelectorAll(".item")) {
                    if (item.articleId === id) {
                        updateItemRead(item, value);
                    }
                }
            } catch (_) {} finally { toggle.disabled = false; }
        }
        toggle.onclick = () => setRead(!isRead);
        readerArchive = element("button", null, "archive-toggle");
        readerArchive.articleId = id;
        paintArchive(readerArchive, selectedItem?.articleId === id ? selectedItem.archived : a.archived);
        const archiveButton = readerArchive;
        archiveButton.onclick = () => archiveArticle(id, !archiveButton.archived);
        readerBookmark = bookmarkButton(id, rowBookmark && rowBookmark.bookmarked !== previousBookmark
            ? rowBookmark.bookmarked : a.bookmarked);
        meta.append(document.createTextNode(" · "), readerBookmark, document.createTextNode(" · "), toggle, document.createTextNode(" · "), readerArchive);
        page.append(meta, exportControls(a));
        const content = element("div", null, "content");
        observeArticleImages(content);
        if (a.html) content.innerHTML = a.html; // Server reconstructs allowlisted HTML.
        else {
            if (a.summary) content.append(element("p", a.summary));
            content.append(element("div", "Full article unavailable (" + a.parse_status + ").", "message"));
        }
        page.append(content);
        reader.replaceChildren(page);
        checkArticleImages(content);
        if (mark && !isRead && a.state_ready !== false) setRead(true);
    } catch (err) {
        if (version === detailVersion) message(reader, "Cannot load article: " + err.message);
    }
}
// Continue in sidebar order without revisiting overlapping lists.
// Arrow Down advances through feeds; archive preserves section-wide selection.
// All articles has no successor.
function nextFeed(current, preserveSection = false) {
    if (!current) return null;
    const feeds = Array.from(sources.querySelectorAll(".source[data-feed]"));
    let last = current;
    if (!current.hasAttribute("data-feed")) {
        const folder = current.closest("details.feed-folder");
        if (!folder) return null;
        if (preserveSection) {
            const folders = Array.from(sources.querySelectorAll("details.feed-folder"));
            const index = folders.indexOf(folder);
            if (index < 0) return null;
            for (const next of folders.slice(index + 1)) {
                if (Array.from(next.querySelectorAll(".source[data-feed]")).some(
                    b => viewMode === "all" || Number(b.querySelector(".count").textContent) > 0))
                    return next.querySelector(".source:not([data-feed])");
            }
            return null;
        }
        last = Array.from(folder.querySelectorAll(".source[data-feed]")).at(-1);
    }
    const index = feeds.indexOf(last);
    if (index < 0) return null;
    // Sidebar visibility is deferred, so consult the current view counts.
    return feeds.slice(index + 1).find(b => viewMode === "all" || Number(b.querySelector(".count").textContent) > 0) || null;
}
async function advanceFeed(markFirst = true, preserveSection = false) {
    crossingFeed = true;
    try {
        let version = listVersion;
        await readWrites;
        if (version !== listVersion) return;
        let button;
        while ((button = nextFeed(selectedSource, preserveSection))) {
            const folder = button.closest("details.feed-folder");
            if (folder) folder.open = true;
            const pending = selectSource(button, markFirst);
            version = listVersion;
            const first = await pending;
            if (version !== listVersion || selectedSource !== button) return;
            button.scrollIntoView({block: "nearest", inline: "nearest"});
            // A stale sidebar count can point at an empty list. Continue past it,
            // but stop on a failed request rather than silently skipping articles.
            if (first !== null) return first;
        }
    } finally {
        crossingFeed = false;
    }
}
// Navigate or archive from any pane, without scrolling the reader.
document.addEventListener("keydown", async e => {
    const archive = e.key === "Backspace" || e.key === "Delete";
    if (!archive && e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey ||
        e.target.closest("dialog, .source-menu, input, textarea, select, [contenteditable=true]")) return;
    if (mobile && deck.dataset.pane !== "reader") return;
    e.preventDefault();
    if (loadingList || crossingFeed) return;
    if (archive) {
        if (!e.repeat && selectedItem && !selectedItem.archived) await archiveArticle(selectedItem.articleId, true);
        return;
    }
    await navigateArticle(e.key === "ArrowDown" ? 1 : -1);
});
async function navigateArticle(direction) {
    if (loadingList || crossingFeed) return;
    const items = Array.from(articles.querySelectorAll(".item"));
    const index = items.indexOf(selectedItem);
    let nextIndex = index < 0 ? 0 : index + direction;
    while (items[nextIndex]?.hidden) nextIndex += direction;
    const next = items[nextIndex];
    const select = item => {
        item.click();
        if (!item.hidden) item.scrollIntoView({block: "nearest", inline: "nearest"});
    };
    if (next) {
        select(next);
    } else if (direction > 0) {
        const more = articles.querySelector(".more");
        if (more) {
            const version = listVersion;
            const previous = selectedItem;
            more.remove();
            const first = await loadList(true);
            if (version !== listVersion || previous !== selectedItem) return;
            if (first) return select(first);
            if (first !== null || articles.querySelector(".more")) return;
        }
        await advanceFeed();
    }
}
function resize(pane, width) {
    const left = sources.getBoundingClientRect().width;
    const mid = articles.getBoundingClientRect().width;
    const minimum = pane === "sources" ? 110 : 160;
    const other = pane === "sources" ? mid : left;
    const maximum = Math.max(minimum, deck.clientWidth - other - 250);
    deck.style.setProperty(pane === "sources" ? "--left" : "--middle",
        Math.round(Math.min(maximum, Math.max(minimum, width))) + "px");
}
for (const splitter of document.querySelectorAll(".split")) {
    const pane = splitter.dataset.pane;
    const target = document.getElementById(pane);
    let startX, startWidth;
    splitter.addEventListener("pointerdown", e => {
        if (e.button !== 0) return;
        startX = e.clientX;
        startWidth = target.getBoundingClientRect().width;
        splitter.setPointerCapture(e.pointerId);
        splitter.classList.add("dragging");
        document.body.classList.add("dragging");
    });
    splitter.addEventListener("pointermove", e => {
        if (splitter.hasPointerCapture(e.pointerId)) resize(pane, startWidth + e.clientX - startX);
    });
    splitter.addEventListener("lostpointercapture", () => {
        splitter.classList.remove("dragging");
        document.body.classList.remove("dragging");
    });
    splitter.addEventListener("keydown", e => {
        if (!["ArrowLeft", "ArrowRight"].includes(e.key)) return;
        e.preventDefault();
        resize(pane, target.getBoundingClientRect().width + (e.key === "ArrowLeft" ? -16 : 16));
    });
}
if (mobile) setupMobile();
if (typeof setInterval === "function") setInterval(refreshArticles, REFRESH_INTERVAL);
loadSources();


