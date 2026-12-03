// Usage: node engines.js node|npm <version>  (reads frontend/package.json engines)
// Exit 0 when the version is in range, 1 when not; always prints the range.
const fs = require("node:fs");
const path = require("node:path");

const [name, version] = process.argv.slice(2);
const pkg = path.join(__dirname, "..", "..", "frontend", "package.json");
const range = JSON.parse(fs.readFileSync(pkg, "utf8")).engines?.[name];
if (!range || !version) {
  console.error("usage: engines.js node|npm <version>");
  process.exit(2);
}
const parse = (s) => {
  const p = s.split(".").map(Number);
  return [p[0] || 0, p[1] || 0, p[2] || 0];
};
const cmp = (a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2];
const v = parse(version.replace(/^v/, ""));
const ok = range.split(/\s+/).every((c) => {
  const m = /^(>=|<)(\d+(?:\.\d+){0,2})$/.exec(c);
  if (!m) {
    console.error(`unsupported range clause: ${c}`);
    process.exit(2);
  }
  const d = cmp(v, parse(m[2]));
  return m[1] === ">=" ? d >= 0 : d < 0;
});
console.log(range);
process.exit(ok ? 0 : 1);
