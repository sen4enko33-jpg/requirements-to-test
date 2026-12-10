// The small part of Markdown that the model writes (**bold**, `code`, "- " and "1. " lists, "# " headings), parsed into
// plain data; app.js turns it into DOM nodes with textContent. No HTML is ever produced or parsed: a <script> or an
// <img onerror> in an answer stays text. Citations [doc_id#0001] become their own parts. Pure, so tests run it in node.
"use strict";
(function (root) {
  const INLINE = /(\*\*[^*\n]+?\*\*|`[^`\n]+`|\[[A-Za-z0-9_.-]+#\d{4}\])/g;
  const BULLET = /^\s*[-*•]\s+(.*)$/;
  const NUMBERED = /^\s*(\d{1,3})[.)]\s+(.*)$/;
  const HEADING = /^\s*#{1,6}\s+(.*)$/;

  // "a **b** `c` [d#0001]" -> [{t:"text",v:"a "}, {t:"b",v:"b"}, {t:"text",v:" "}, {t:"code",v:"c"}, ...]
  function inline(text) {
    const out = [];
    let last = 0;
    for (const m of text.matchAll(INLINE)) {
      if (m.index > last) out.push({ t: "text", v: text.slice(last, m.index) });
      const s = m[0];
      if (s.startsWith("**")) out.push({ t: "b", v: s.slice(2, -2) });
      else if (s.startsWith("`")) out.push({ t: "code", v: s.slice(1, -1) });
      else out.push({ t: "ref", v: s.slice(1, -1) });
      last = m.index + s.length;
    }
    if (last < text.length) out.push({ t: "text", v: text.slice(last) });
    return out;
  }

  // text -> blocks: {t:"p"|"h", parts}, {t:"ul", items}, {t:"ol", start, items}, {t:"gap"} (an empty line)
  function parse(text) {
    const blocks = [];
    let list = null;
    for (const line of String(text).split("\n")) {
      const b = line.match(BULLET), n = line.match(NUMBERED);
      if (b || n) {
        const type = b ? "ul" : "ol";
        if (!list || list.t !== type) {
          list = { t: type, items: [] };
          if (n) list.start = Number(n[1]);
          blocks.push(list);
        }
        list.items.push(inline(b ? b[1] : n[2]));
        continue;
      }
      list = null;
      if (!line.trim()) {
        if (blocks.length && blocks[blocks.length - 1].t !== "gap") blocks.push({ t: "gap" });
        continue;
      }
      const h = line.match(HEADING);
      blocks.push(h ? { t: "h", parts: inline(h[1]) } : { t: "p", parts: inline(line) });
    }
    while (blocks.length && blocks[blocks.length - 1].t === "gap") blocks.pop();
    return blocks;
  }

  root.RA_MD = { parse, inline };
  if (typeof module !== "undefined" && module.exports) module.exports = { parse, inline };
})(typeof globalThis !== "undefined" ? globalThis : this);
