(() => {
  "use strict";

  const selectors = typeof module !== "undefined" && module.exports
    ? require("./selectors.js")
    : globalThis.AGB_SELECTORS;

  const BLOCK_TAGS = new Set(["article", "div", "main", "section", "figure", "figcaption", "dl", "dt", "dd"]);
  const CHROME_TAGS = new Set([
    "button", "script", "style", "svg", "input", "textarea", "select", "template", "noscript",
    "copy-button", "code-block-actions", "response-actions", "user-query-actions", "mat-icon",
  ]);

  const tag = (node) => (node?.localName || node?.tagName || "").toLowerCase();
  const attr = (node, name) => node?.getAttribute?.(name) ?? null;
  const children = (node) => Array.from(node?.childNodes ?? node?.children ?? []);
  const classes = (node) => (attr(node, "class") || "").split(/\s+/);
  const block = (value) => value ? `\n\n${value}\n\n` : "";

  function escapeText(value) {
    return value.replace(/\0/g, "").replace(/[\t\n\f\r ]+/g, " ").replace(/[\\`*_~\[\]<>]/g, "\\$&");
  }

  function inlineFormat(value, delimiter) {
    const inner = value.trim();
    if (!inner) return value;
    return value.replace(inner, () => delimiter + inner + delimiter);
  }

  function backtickFence(value, minimum) {
    const runs = value.match(/`+/g) ?? [];
    return "`".repeat(runs.reduce((length, run) => Math.max(length, run.length + 1), minimum));
  }

  function safeLink(destination) {
    if (!destination?.trim() || /[\x00-\x1f\x7f]/.test(destination)) return null;
    try {
      const parsed = new URL(destination, selectors.GEMINI_ORIGIN);
      if (!["http:", "https:", "mailto:", "tel:"].includes(parsed.protocol)) return null;
    } catch {
      return null;
    }
    return destination.trim().replace(/[\s()<>\\]/gu, (char) => {
      if (char === "(") return "%28";
      if (char === ")") return "%29";
      return encodeURIComponent(char);
    });
  }

  function isChrome(node) {
    return CHROME_TAGS.has(tag(node)) || node?.hidden === true || attr(node, "hidden") !== null ||
      attr(node, "aria-hidden") === "true" || attr(node, "role") === "button" ||
      classes(node).includes("cdk-visually-hidden");
  }

  function findDescendant(node, predicate) {
    for (const child of children(node)) {
      if (predicate(child)) return child;
      const found = findDescendant(child, predicate);
      if (found) return found;
    }
    return null;
  }

  function texAnnotation(node) {
    return tag(node) === "annotation" && attr(node, "encoding") === "application/x-tex";
  }

  function displayMath(node) {
    return attr(node, "display") === "block" || attr(node, "data-display") === "true" ||
      classes(node).some((name) => name === "katex-display" || name === "math-display");
  }

  function mathText(node) {
    const ownMath = attr(node, "data-math");
    if (texAnnotation(node)) return node.textContent || "";
    const mathWrapper = ownMath !== null || displayMath(node) || classes(node).includes("katex");
    if (!mathWrapper && attr(node, "aria-hidden") !== "true") return null;

    const annotation = findDescendant(node, texAnnotation);
    if (!mathWrapper) return annotation?.textContent ?? null;
    const nestedMath = findDescendant(node, (child) => attr(child, "data-math") !== null);
    return annotation?.textContent || ownMath || attr(nestedMath, "data-math") ||
      (ownMath !== null ? node.textContent || "" : null);
  }

  function insideChrome(node, boundary) {
    for (let current = node; current && current !== boundary; current = current.parentElement) {
      if (isChrome(current)) return true;
    }
    return false;
  }

  function codeLanguage(pre, code) {
    for (const node of [code, pre]) {
      const language = classes(node).find((name) => /^language-[\w+#.-]+$/i.test(name));
      if (language) return language.slice("language-".length);
    }

    // Gemini places the label before the code, inside its own header or decoration.
    for (let current = pre; current.parentElement; current = current.parentElement) {
      const parent = current.parentElement;
      const siblings = children(parent);
      const preceding = siblings.slice(0, siblings.indexOf(current)).filter((node) => tag(node) && !isChrome(node));
      const sibling = preceding.at(-1);
      if (sibling) {
        const isHeader = tag(sibling) === "header" || classes(sibling).some((name) =>
          name === "code-block-header" || name === "code-block-decoration");
        const candidates = attr(sibling, "data-test-id") === "code-language" ? [sibling] : [];
        if (isHeader) {
          for (const selector of selectors.codeLanguage.slice(1)) {
            candidates.push(...(sibling.querySelectorAll?.(selector) ?? []));
          }
          candidates.push(...(sibling.querySelectorAll?.("span") ?? []));
          if (!children(sibling).some((node) => tag(node) === "button")) candidates.push(sibling);
        }
        for (const label of candidates) {
          if (insideChrome(label, parent)) continue;
          const language = label.textContent?.trim().toLowerCase().replace(/\s+/g, "-");
          if (/^[\w+#.-]{1,32}$/.test(language || "")) return language;
        }
        break;
      }
      if (tag(parent) !== "div" || siblings.some((node) => tag(node) && node !== current && !isChrome(node))) break;
    }
    return "";
  }

  function renderList(node, context) {
    const ordered = tag(node) === "ol";
    const start = attr(node, "start");
    let number = /^-?\d{1,8}$/.test(start || "") ? Number(start) : 1;
    const items = [];
    for (const item of children(node)) {
      if (tag(item) !== "li" || isChrome(item)) continue;
      const value = attr(item, "value");
      if (ordered && /^-?\d{1,8}$/.test(value || "")) number = Number(value);
      const prefix = ordered ? `${number++}. ` : "- ";
      const [first, ...rest] = renderChildren(item, context).trim().split("\n");
      if (!first && !rest.length) continue;
      const indent = " ".repeat(prefix.length);
      items.push([prefix + first, ...rest.map((line) => line ? indent + line : "")].join("\n"));
    }
    return block(items.join("\n"));
  }

  function tableRows(node) {
    return children(node).flatMap((child) => {
      if (tag(child) === "tr") return [child];
      if (["thead", "tbody", "tfoot"].includes(tag(child))) return tableRows(child);
      return [];
    });
  }

  function renderTable(node, context) {
    const rows = tableRows(node).map((row) => {
      const cells = children(row).filter((child) => ["th", "td"].includes(tag(child)));
      return {
        heading: tag(row.parentElement) === "thead" || cells.some((cell) => tag(cell) === "th"),
        cells: cells.map((cell) => {
          const value = context.restore(renderChildren(cell, context).trim())
            .replace(/\|/g, "\\|").replace(/\s*\n\s*/g, "<br>");
          return context.protect(value);
        }),
      };
    }).filter((row) => row.cells.length);
    if (!rows.length) return "";
    const width = Math.max(...rows.map((row) => row.cells.length));
    const formatRow = (cells) => `| ${Array.from({ length: width }, (_, i) => cells[i] || "").join(" | ")} |`;
    const header = rows[0].heading ? rows.shift().cells : [];
    return block([formatRow(header), formatRow(Array(width).fill("---")),
      ...rows.map((row) => formatRow(row.cells))].join("\n"));
  }

  function renderChildren(node, context) {
    const nodes = children(node);
    return nodes.length ? nodes.map((child) => render(child, context)).join("") :
      escapeText(node?.textContent || "");
  }

  function render(node, context) {
    if (node?.nodeType === 3) return escapeText(node.nodeValue ?? node.textContent ?? "");
    if (!node || (node.nodeType && ![1, 9, 11].includes(node.nodeType))) return "";

    const name = tag(node);
    const math = mathText(node);
    if (math !== null) {
      const tex = math.trim();
      if (!tex) return "";
      const display = displayMath(node) || displayMath(node.parentElement);
      const literal = display ? tex.split("\n").map(context.protect).join("\n") : context.protect(tex);
      return display ? block(`$$\n${literal}\n$$`) : `$${literal}$`;
    }
    if (isChrome(node)) return "";

    if (name === "code-block" || classes(node).includes("code-block")) {
      const pre = findDescendant(node, (child) => tag(child) === "pre");
      if (pre) return render(pre, context);
    }
    if (name === "pre") {
      const code = findDescendant(node, (child) => tag(child) === "code");
      const raw = ((code || node).textContent || "").replace(/\r\n?/g, "\n");
      const fence = backtickFence(raw, 3);
      const lines = raw.replace(/\n$/, "").split("\n").map(context.protect).join("\n");
      return block(`${fence}${codeLanguage(node, code)}\n${lines}\n${fence}`);
    }
    if (name === "code") {
      const raw = (node.textContent || "").replace(/\r?\n/g, " ");
      const fence = backtickFence(raw, 1);
      const pad = /^`|`$|^ .* $/.test(raw) && /\S/.test(raw) ? " " : "";
      return raw ? context.protect(fence + pad + raw + pad + fence) : "";
    }
    if (name === "ul" || name === "ol") return renderList(node, context);
    if (name === "table") return renderTable(node, context);
    if (name === "hr") return block("---");
    if (name === "br") return "\n";

    const content = renderChildren(node, context);
    if (/^h[1-6]$/.test(name)) {
      const heading = content.trim().replace(/\s*\n\s*/g, " ");
      return heading ? block("#".repeat(Number(name[1])) + " " + heading) : "";
    }
    if (name === "p" || BLOCK_TAGS.has(name)) return block(content.trim());
    if (name === "b" || name === "strong") return inlineFormat(content, "**");
    if (name === "i" || name === "em") return inlineFormat(content, "*");
    if (name === "s" || name === "del" || name === "strike") return inlineFormat(content, "~~");
    if (name === "blockquote") {
      const quote = content.trim();
      return quote ? block(quote.split("\n").map((line) => line ? "> " + line : ">").join("\n")) : "";
    }
    if (name === "a") {
      const link = safeLink(attr(node, "href"));
      if (link && content.trim()) return `[${content.trim()}](${link})`;
    }
    return content;
  }

  function toMarkdown(node) {
    const literals = [];
    const context = {
      protect(value) {
        return `\0${literals.push(value) - 1}\0`;
      },
      restore(value) {
        return value.replace(/\0(\d+)\0/g, (_, index) => literals[index]);
      },
    };
    const markdown = render(node, context).replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    return context.restore(markdown);
  }

  const converter = Object.freeze({ toMarkdown });
  globalThis.AGB_MD = converter;
  if (typeof module !== "undefined" && module.exports) module.exports = converter;
})();
