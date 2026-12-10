"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");

const resources = path.resolve(__dirname, "..", "MacApp", "Resources");
const marked = require(path.join(resources, "marked.min.js"));
const katex = require(path.join(resources, "katex", "katex.min.js"));
const normalizeBracketMath = require(path.join(resources, "math-normalizer.js"));
const renderMathSource = require(path.join(resources, "math-delimiters.js"));

const markdown = marked.parse(
  "# 内容检查\n\n**Markdown** table:\n\n| Name | Value |\n| --- | --- |\n| A | 1 |\n\n![pixel](data:image/png;base64,aGVsbG8=)",
  { gfm: true, breaks: true },
);
assert.match(markdown, /<h1>内容检查<\/h1>/);
assert.match(markdown, /<strong>Markdown<\/strong>/);
assert.match(markdown, /<table>/);
assert.match(markdown, /<img src="data:image\/png;base64,aGVsbG8=" alt="pixel">/);

const inlineMath = katex.renderToString("E=mc^2", { throwOnError: false });
const displayMath = katex.renderToString("\\int_0^1 x^2\\,dx", {
  displayMode: true,
  throwOnError: false,
});
assert.match(inlineMath, /class="katex"/);
assert.match(displayMath, /katex-display/);

const bracketedEquation = normalizeBracketMath(
  "泰勒公式如下：[ f(x)=\\sum_{k=0}^{\\infty}\\frac{f^{(k)}(x_0)}{k!}(x-x_0)^k ]",
);
assert.match(bracketedEquation, /\$\$\nf\(x\)=\\sum/);
const latexDelimitedEquation = "\\[\nf(x)=\\sum_{k=0}^{\\infty}\\frac{f^{(k)}(x_0)}{k!}(x-x_0)^k\n\\]";
assert.equal(normalizeBracketMath(latexDelimitedEquation), latexDelimitedEquation);
assert.match(katex.renderToString("f(x)=\\sum_{k=0}^{\\infty}\\frac{x^k}{k!}", {
  displayMode: true,
  throwOnError: false,
}), /katex-display/);
assert.equal(normalizeBracketMath("A list:\n\n[\nfirst item\n]"), "A list:\n\n[\nfirst item\n]");

const renderedSource = renderMathSource(
  "Inline $E=mc^2$ and display $$\\int_0^1 x^2\\,dx=\\frac{1}{3}$$; `$$literal$$`",
  (expression, displayMode) => katex.renderToString(expression, {displayMode, throwOnError: false}),
);
assert.match(renderedSource, /class="katex"/);
assert.match(renderedSource, /class="katex-display"/);
assert.match(renderedSource, /`\$\$literal\$\$`/);
const renderedLatexDelimited = renderMathSource(latexDelimitedEquation, (expression, displayMode) =>
  katex.renderToString(expression, {displayMode, throwOnError: false}),
);
assert.match(renderedLatexDelimited, /class="katex-display"/);

console.log("Rich content smoke: Markdown, images, and inline/display math passed");
