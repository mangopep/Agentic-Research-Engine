// Parse every Mermaid block in the given Markdown files. Syntax only: layout is not rendered.
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const dom = new JSDOM("<!doctype html><body></body>");
globalThis.window = dom.window;
globalThis.document = dom.window.document;
const { default: mermaid } = await import("mermaid");

const files = process.argv.slice(2);
let total = 0;
let failed = 0;
for (const file of files) {
  const text = readFileSync(file, "utf8");
  for (const match of text.matchAll(/^([ \t]*)```mermaid[^\n]*\n([\s\S]*?)^\1```/gm)) {
    total += 1;
    const line = text.slice(0, match.index).split("\n").length;
    try {
      await mermaid.parse(match[2]);
    } catch (error) {
      failed += 1;
      console.error(`${file}:${line}: ${String(error.message).split("\n").slice(0, 4).join(" | ")}`);
    }
  }
}
console.log(`mermaid: ${total} diagrams in ${files.length} files, ${failed} invalid`);
process.exit(failed || !total ? 1 : 0);
