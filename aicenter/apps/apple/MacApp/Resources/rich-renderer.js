(() => {
  const root = document.getElementById("conversation");
  const bytes = Uint8Array.from(atob(window.richPayloadBase64 || ""), character => character.charCodeAt(0));
  const config = JSON.parse(new TextDecoder().decode(bytes));
  const messages = new Map();

  function reportHeight() {
    const height = Math.ceil(Math.max(root.scrollHeight, document.body.scrollHeight));
    window.webkit?.messageHandlers?.contentHeight?.postMessage(height);
  }

  function isRawHTML(source) {
    return /^\s*(?:<!doctype\s+html|<html\b|<body\b)/i.test(source);
  }

  function workspaceAssetURL(source) {
    if (!config.assetBaseURL || !config.workspace) return null;
    let target;
    let workspaceRoot;
    try {
      workspaceRoot = new URL(`file://${config.workspace.replace(/\/$/, "")}/`);
      target = new URL(source, workspaceRoot);
      if (target.protocol !== "file:" || (target.host && target.host !== "localhost")) return null;
    } catch { return null; }

    let targetPath;
    let rootPath;
    try {
      targetPath = decodeURIComponent(target.pathname);
      rootPath = decodeURIComponent(workspaceRoot.pathname).replace(/\/$/, "");
    } catch { return null; }
    if (!targetPath.startsWith(`${rootPath}/`)) return null;
    const relative = targetPath.slice(rootPath.length + 1).split("/").map(encodeURIComponent).join("/");
    return new URL(relative, config.assetBaseURL).toString();
  }

  function safeImageURL(source) {
    if (typeof source !== "string") return null;
    const trimmed = source.trim();
    if (/^https?:\/\//i.test(trimmed) || /^data:image\//i.test(trimmed) || /^blob:/i.test(trimmed)) return trimmed;
    return workspaceAssetURL(trimmed);
  }

  function renderMarkdown(source) {
    let html = source;
    if (!isRawHTML(source) && window.normalizeBracketMath) {
      html = window.normalizeBracketMath(html);
    }
    if (!isRawHTML(html) && window.katex?.renderToString && window.renderMathSource) {
      html = window.renderMathSource(html, (expression, displayMode) => {
        const rendered = window.katex.renderToString(expression, {displayMode, throwOnError: false});
        return DOMPurify.sanitize(rendered, {USE_PROFILES: {html: true, mathMl: true}});
      });
    }

    if (!isRawHTML(html) && window.marked) {
      const renderer = new marked.Renderer();
      renderer.link = token => {
        if (/\.html?(?:[?#].*)?$/i.test(token.href || "")) {
          const url = workspaceAssetURL(token.href);
          if (url) return `<a href="${url}">${token.text}</a>`;
        }
        return false;
      };
      html = marked.parse(html, {gfm: true, breaks: true, renderer});
    } else {
      const parsed = new DOMParser().parseFromString(html, "text/html");
      for (const element of parsed.querySelectorAll("a[href],link[href],img[src],source[src]")) {
        const attribute = element.matches("a[href],link[href]") ? "href" : "src";
        const original = element.getAttribute(attribute);
        const target = original && workspaceAssetURL(original);
        if (target) element.setAttribute(attribute, target);
      }
      const headStyles = [...parsed.head.querySelectorAll("style,link[rel~='stylesheet']")]
        .map(element => element.outerHTML);
      html = [...headStyles, parsed.body.innerHTML].join("\n");
    }
    return DOMPurify.sanitize(html, {USE_PROFILES: {html: true, mathMl: true}, ADD_TAGS: ["link"]});
  }

  function prepareLinksAndImages(container) {
    for (const image of [...container.querySelectorAll("img[src]")]) {
      const url = safeImageURL(image.getAttribute("src"));
      if (url) image.src = url;
      else image.remove();
    }
    for (const link of container.querySelectorAll("a[href]")) {
      const url = new URL(link.href, location.href);
      if (!["http:", "https:", "mailto:"].includes(url.protocol)) {
        link.removeAttribute("href");
      } else if ((url.protocol === "http:" || url.protocol === "https:") && /\/assets\/.*\.html?$/i.test(url.pathname)) {
        link.dataset.workspacePreview = "true";
      } else if (url.protocol === "http:" || url.protocol === "https:") {
        link.target = "_blank";
        link.rel = "noopener noreferrer";
      }
    }
  }

  function appendImages(container, images) {
    for (const imageData of images || []) {
      const url = safeImageURL(imageData.src);
      if (!url) continue;
      const image = document.createElement("img");
      image.src = url;
      image.alt = imageData.alt || "";
      image.loading = "lazy";
      container.append(image);
    }
  }

  function appendPreviewLink(article, item) {
    let href = item.previewAssetURL;
    if (!href && item.hasNativePreview) href = `aicenter-preview://item/${encodeURIComponent(item.id)}`;
    if (!href) return;
    const link = document.createElement("a");
    link.href = href;
    link.className = "message-preview";
    link.textContent = "Preview HTML";
    article.append(link);
  }

  function renderMessage(item) {
    const article = document.createElement("article");
    article.className = item.type === "userMessage" ? "message message-user" : "message message-assistant";
    article.dataset.itemId = item.id;

    if (item.type === "commandExecution") {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = item.command || "命令";
      const output = document.createElement("pre");
      output.textContent = item.output || "";
      details.append(summary, output);
      article.append(details);
      appendPreviewLink(article, item);
      return article;
    }

    const content = document.createElement("div");
    content.className = "message-content";
    content.innerHTML = renderMarkdown(String(item.text || ""));
    prepareLinksAndImages(content);
    appendImages(content, item.images);
    article.append(content);
    appendPreviewLink(article, item);
    return article;
  }

  window.applyConversationDeltaFromBase64 = encoded => {
    const deltaBytes = Uint8Array.from(atob(encoded || ""), character => character.charCodeAt(0));
    const delta = JSON.parse(new TextDecoder().decode(deltaBytes));
    for (const id of delta.remove || []) {
      messages.get(id)?.remove();
      messages.delete(id);
    }
    for (const item of delta.items || []) {
      const next = renderMessage(item);
      const previous = messages.get(item.id);
      if (previous) previous.replaceWith(next);
      else root.append(next);
      messages.set(item.id, next);
    }
    if (delta.order) {
      for (const id of delta.order) {
        const node = messages.get(id);
        if (node) root.append(node);
      }
    }
    reportHeight();
  };

  const observer = new ResizeObserver(reportHeight);
  observer.observe(root);
  window.addEventListener("load", reportHeight);
  requestAnimationFrame(reportHeight);
})();
