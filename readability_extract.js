"use strict";

// Input is a JSON object on stdin; the publisher HTML is never executed.
const fs = require("node:fs");
const Readability = require("./vendor/mozilla-readability/Readability.js");
let JSDOM;
try {
    ({ JSDOM } = require("jsdom"));
} catch (error) {
    // Debian installs the module here even when using a non-Debian Node binary.
    if (error.code !== "MODULE_NOT_FOUND") throw error;
    ({ JSDOM } = require("/usr/share/nodejs/jsdom"));
}
try {
    const { html, url } = JSON.parse(fs.readFileSync(0, "utf8"));
    // Never enable runScripts or resources: neither scripts nor remote
    // resource requests are necessary to parse already-downloaded HTML.
    const dom = new JSDOM(html, url ? { url } : {});
    try {
        const result = new Readability(dom.window.document).parse();
        process.stdout.write(JSON.stringify(result ? result.content : null));
    } finally {
        dom.window.close();
    }
} catch (error) {
    process.stderr.write(String(error) + "\n");
    process.exitCode = 1;
}
