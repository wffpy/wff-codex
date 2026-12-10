"use strict";

(function (root, factory) {
  const renderMathSource = factory();
  if (typeof module === "object" && module.exports) module.exports = renderMathSource;
  if (root) root.renderMathSource = renderMathSource;
})(typeof globalThis === "undefined" ? this : globalThis, function () {
  const delimiters = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|\$([^$\n]+?)\$/g;
  const code = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`+[^`\n]*`+|<pre\b[\s\S]*?<\/pre\s*>|<code\b[\s\S]*?<\/code\s*>)/gi;

  return function renderMathSource(source, render) {
    const protectedSegments = [];
    const prepared = String(source).replace(code, segment => {
      const index = protectedSegments.push(segment) - 1;
      return `\u0000MATH_CODE_${index}\u0000`;
    });
    const rendered = prepared.replace(delimiters, (whole, displayDollar, displayBracket, inlineParen, inlineDollar) => {
      const expression = displayDollar ?? displayBracket ?? inlineParen ?? inlineDollar;
      const displayMode = displayDollar !== undefined || displayBracket !== undefined;
      try {
        const result = render(expression.trim(), displayMode);
        return typeof result === "string" ? result : whole;
      } catch {
        return whole;
      }
    });
    return rendered.replace(/\u0000MATH_CODE_(\d+)\u0000/g, (_, index) => protectedSegments[Number(index)]);
  };
});
