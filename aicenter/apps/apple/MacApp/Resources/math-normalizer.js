"use strict";

(function (root, factory) {
  const normalizeBracketMath = factory();
  if (typeof module === "object" && module.exports) module.exports = normalizeBracketMath;
  if (root) root.normalizeBracketMath = normalizeBracketMath;
})(typeof globalThis === "undefined" ? this : globalThis, function () {
  return function normalizeBracketMath(source) {
    return String(source).replace(/\\?\[\s*([\s\S]*?)\s*\\?\]/g,
      (block, expression) => {
        if (block.startsWith("\\[") && block.endsWith("\\]")) return block;
        if (!/\\(?:sum|frac|int|sqrt|lim|prod|alpha|beta|gamma|infty|partial|cdot|times|left|right|begin|mathrm|mathbb|text)\b/.test(expression)) {
          return block;
        }
        return `$$\n${expression.trim()}\n$$`;
      });
  };
});
