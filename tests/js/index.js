// Makes `node --test tests/js` work. Since Node 22 each --test argument is a file or a glob,
// and a bare directory is loaded like require("./tests/js"), which lands here. This loads
// every *.test.mjs beside it, so the directory form runs the same tests as the glob CI uses
// (node --test "tests/js/**/*.test.{js,mjs,cjs}"), which doesn't match this file.
"use strict";
const { readdirSync } = require("node:fs");
const { join } = require("node:path");
const { pathToFileURL } = require("node:url");

for (const name of readdirSync(__dirname).filter((n) => n.endsWith(".test.mjs")).sort()) {
  import(pathToFileURL(join(__dirname, name)).href);
}
