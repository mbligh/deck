// Run with: node --test tests/test_image_errors.js
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup() {
    const document = {
        querySelector: () => ({}),
        querySelectorAll: () => [],
        addEventListener() {},
        createElement(tag) {
            return {tagName: tag.toUpperCase(), children: [],
                append(...nodes) { this.children.push(...nodes); }};
        },
        createTextNode: text => text,
    };
    const code = fs.readFileSync(path.join(__dirname, "../dashboard/static/app.js"), "utf8");
    const context = vm.createContext({document});
    vm.runInContext(code.replace(/\nloadSources\(\);\s*$/, ""), context);
    const image = ({alt = "", complete = false, naturalWidth = 0, linked = false} = {}) => ({
        tagName: "IMG", src: "https://example.com/photo.jpg", alt, complete, naturalWidth,
        closest: () => linked ? {} : null,
        replaceWith(node) { this.replacement = node; },
    });
    const content = images => ({
        addEventListener(type, handler, capture) {
            assert.equal(type, "error");
            assert.equal(capture, true);
            this.errorHandler = handler;
        },
        contains: target => images.includes(target) && !target.replacement,
        querySelectorAll: () => images,
    });
    return {context, image, content};
}

test("failed image shows compact fallback with no-referrer direct link", () => {
    const {context, image, content} = setup();
    const img = image();
    const container = content([img]);
    context.observeArticleImages(container);
    container.errorHandler({target: img});
    const placeholder = img.replacement;
    assert.equal(placeholder.className, "image-unavailable");
    assert.equal(placeholder.children[0], "Image unavailable");
    const link = placeholder.children[2];
    assert.equal(link.href, img.src);
    assert.equal(link.target, "_blank");
    assert.equal(link.rel, "noopener noreferrer");
    // A second queued error for a replaced image does not add another fallback.
    container.errorHandler({target: img});
    assert.equal(img.replacement, placeholder);
});

test("cached broken image is caught while loaded and pending photos remain", () => {
    const {context, image, content} = setup();
    const broken = image({complete:true, alt:"Featured photo"});
    const loaded = image({complete:true, naturalWidth:500});
    const pending = image();
    context.checkArticleImages(content([broken, loaded, pending]));
    assert.equal(broken.replacement.children[0], "Image unavailable: Featured photo");
    assert.equal(loaded.replacement, undefined);
    assert.equal(pending.replacement, undefined);
});

test("linked image keeps existing link instead of nesting a second anchor", () => {
    const {context, image, content} = setup();
    const img = image({linked:true});
    const container = content([img]);
    context.observeArticleImages(container);
    container.errorHandler({target: img});
    assert.equal(img.replacement.children[1], " — open link ↗");
    assert.equal(img.replacement.children.length, 2);
});
