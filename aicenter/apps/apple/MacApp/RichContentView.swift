import AppKit
import SwiftUI
import WebKit
import AICenterCore
import AICenterMacModel

struct ConversationRichContentView: View {
    let items: [HistoryItem]
    let gatewayBaseURL: URL
    let threadID: String?
    let workspace: String?
    let workspaceAssetURL: (String) -> URL?
    let onPreviewAsset: (URL) -> Void
    let onPreviewItem: (String) -> Void
    @State private var height: CGFloat = 36

    var body: some View {
        TranscriptWebView(
            items: items,
            gatewayBaseURL: gatewayBaseURL,
            threadID: threadID,
            workspace: workspace,
            workspaceAssetURL: workspaceAssetURL,
            onPreviewAsset: onPreviewAsset,
            onPreviewItem: onPreviewItem
        ) { measuredHeight in
            let nextHeight = min(max(measuredHeight, 28), 100_000)
            if abs(height - nextHeight) > 1 { height = nextHeight }
        }
        .frame(height: height)
    }
}

private struct TranscriptWebView: NSViewRepresentable {
    let items: [HistoryItem]
    let gatewayBaseURL: URL
    let threadID: String?
    let workspace: String?
    let workspaceAssetURL: (String) -> URL?
    let onPreviewAsset: (URL) -> Void
    let onPreviewItem: (String) -> Void
    let onHeightChange: (CGFloat) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(
            onHeightChange: onHeightChange,
            onPreviewAsset: onPreviewAsset,
            onPreviewItem: onPreviewItem,
            workspaceAssetURL: workspaceAssetURL,
            gatewayBaseURL: gatewayBaseURL
        )
    }

    func makeNSView(context: Context) -> WKWebView {
        let controller = WKUserContentController()
        controller.add(context.coordinator, name: "contentHeight")
        let configuration = WKWebViewConfiguration()
        configuration.userContentController = controller
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        configuration.setURLSchemeHandler(context.coordinator, forURLScheme: "aicenter-resource")

        let webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = context.coordinator
        webView.setValue(false, forKey: "drawsBackground")
        context.coordinator.update(
            items: items,
            threadID: threadID,
            workspace: workspace,
            gatewayBaseURL: gatewayBaseURL,
            in: webView
        )
        return webView
    }

    func updateNSView(_ webView: WKWebView, context: Context) {
        context.coordinator.onHeightChange = onHeightChange
        context.coordinator.onPreviewAsset = onPreviewAsset
        context.coordinator.onPreviewItem = onPreviewItem
        context.coordinator.workspaceAssetURL = workspaceAssetURL
        context.coordinator.update(
            items: items,
            threadID: threadID,
            workspace: workspace,
            gatewayBaseURL: gatewayBaseURL,
            in: webView
        )
    }

    @MainActor
    final class Coordinator: NSObject, WKScriptMessageHandler, WKNavigationDelegate, WKURLSchemeHandler {
        var onHeightChange: (CGFloat) -> Void
        var onPreviewAsset: (URL) -> Void
        var onPreviewItem: (String) -> Void
        var workspaceAssetURL: (String) -> URL?
        let gatewayBaseURL: URL

        private var currentItems: [HistoryItem] = []
        private var threadID: String?
        private var workspace: String?
        private var documentKey: String?
        private var isDocumentReady = false
        private var renderState = TranscriptRenderState()

        init(onHeightChange: @escaping (CGFloat) -> Void,
             onPreviewAsset: @escaping (URL) -> Void,
             onPreviewItem: @escaping (String) -> Void,
             workspaceAssetURL: @escaping (String) -> URL?,
             gatewayBaseURL: URL) {
            self.onHeightChange = onHeightChange
            self.onPreviewAsset = onPreviewAsset
            self.onPreviewItem = onPreviewItem
            self.workspaceAssetURL = workspaceAssetURL
            self.gatewayBaseURL = gatewayBaseURL
        }

        func update(items: [HistoryItem], threadID: String?, workspace: String?,
                    gatewayBaseURL: URL, in webView: WKWebView) {
            currentItems = items
            self.threadID = threadID
            self.workspace = workspace

            let nextDocumentKey = [gatewayBaseURL.absoluteString, threadID ?? "", workspace ?? ""].joined(separator: "\u{0}")
            guard nextDocumentKey == documentKey else {
                documentKey = nextDocumentKey
                isDocumentReady = false
                renderState.reset()
                webView.loadHTMLString(documentHTML(), baseURL: resourceBaseURL)
                return
            }
            guard isDocumentReady else { return }
            synchronizeItems(in: webView)
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            isDocumentReady = true
            renderState.reset()
            synchronizeItems(in: webView)
        }

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            guard message.name == "contentHeight", let value = message.body as? NSNumber else { return }
            DispatchQueue.main.async { self.onHeightChange(CGFloat(value.doubleValue)) }
        }

        func webView(_ webView: WKWebView, start urlSchemeTask: WKURLSchemeTask) {
            guard let url = urlSchemeTask.request.url,
                  url.host == "bundle",
                  let bundleResources = Bundle.module.resourceURL else {
                urlSchemeTask.didFailWithError(URLError(.badURL))
                return
            }

            let relativePath = String(url.path.dropFirst())
            let target = bundleResources.appendingPathComponent(relativePath).standardizedFileURL
            let rootPath = bundleResources.standardizedFileURL.path + "/"
            guard target.path.hasPrefix(rootPath),
                  let data = try? Data(contentsOf: target) else {
                urlSchemeTask.didFailWithError(URLError(.fileDoesNotExist))
                return
            }

            let mimeType: String
            switch target.pathExtension.lowercased() {
            case "js": mimeType = "application/javascript"
            case "css": mimeType = "text/css"
            case "woff": mimeType = "font/woff"
            case "woff2": mimeType = "font/woff2"
            case "ttf": mimeType = "font/ttf"
            case "svg": mimeType = "image/svg+xml"
            default: mimeType = "application/octet-stream"
            }
            let response = URLResponse(url: url, mimeType: mimeType,
                                       expectedContentLength: data.count,
                                       textEncodingName: mimeType.hasPrefix("text/") || mimeType.contains("javascript") ? "utf-8" : nil)
            urlSchemeTask.didReceive(response)
            urlSchemeTask.didReceive(data)
            urlSchemeTask.didFinish()
        }

        func webView(_ webView: WKWebView, stop urlSchemeTask: WKURLSchemeTask) {}

        func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            guard navigationAction.navigationType == .linkActivated,
                  let url = navigationAction.request.url else {
                decisionHandler(.allow)
                return
            }

            if url.scheme == "aicenter-preview", url.host == "item" {
                onPreviewItem(String(url.path.dropFirst()))
                decisionHandler(.cancel)
                return
            }

            if url.host == gatewayBaseURL.host,
               url.port == gatewayBaseURL.port,
               url.path.contains("/assets/"),
               ["html", "htm"].contains(url.pathExtension.lowercased()) {
                onPreviewAsset(url)
                decisionHandler(.cancel)
                return
            }

            if ["http", "https", "mailto"].contains(url.scheme?.lowercased() ?? "") {
                NSWorkspace.shared.open(url)
            }
            decisionHandler(.cancel)
        }

        private var resourceBaseURL: URL { URL(string: "aicenter-resource://bundle/Resources/")! }

        private func documentHTML() -> String {
            var origin = URLComponents()
            origin.scheme = gatewayBaseURL.scheme
            origin.host = gatewayBaseURL.host
            origin.port = gatewayBaseURL.port
            let assetOrigin = origin.string ?? "http://127.0.0.1"
            let assetBaseURL = threadID.map {
                gatewayBaseURL.appendingPathComponent("api/v1/threads/\($0)/assets/").absoluteString
            }
            let config: [String: Any] = [
                "assetBaseURL": assetBaseURL as Any? ?? NSNull(),
                "workspace": workspace as Any? ?? NSNull(),
            ]
            let encodedConfig = (try? JSONSerialization.data(withJSONObject: config)).map { $0.base64EncodedString() } ?? ""

            return """
            <!doctype html>
            <html><head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self' 'unsafe-inline' aicenter-resource:; style-src 'self' 'unsafe-inline' aicenter-resource: \(assetOrigin); font-src 'self' aicenter-resource: data: \(assetOrigin); img-src https: http: data: blob: aicenter-resource:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'">
            <link rel="stylesheet" href="katex/katex.min.css">
            <style>
              :root { color-scheme: light dark; }
              html, body { margin: 0; padding: 0; background: transparent; color: CanvasText; font: 14px -apple-system, BlinkMacSystemFont, sans-serif; }
              body { overflow-wrap: anywhere; }
              #conversation { display: flex; flex-direction: column; gap: 18px; }
              .message { min-width: 0; }
              .message-user { align-self: flex-end; width: min(720px, 94%); padding: 12px; background: rgba(127,127,127,.16); border-radius: 8px; }
              .message-assistant, .message-command { width: 100%; }
              .message-content > :first-child { margin-top: 0; }
              .message-content > :last-child { margin-bottom: 0; }
              p, ul, ol, blockquote, table, pre { margin: 0 0 .8em; }
              h1, h2, h3, h4, h5, h6 { margin: 1em 0 .55em; line-height: 1.25; }
              blockquote { margin-left: 0; padding-left: .9em; border-left: 3px solid rgba(128,128,128,.45); color: #777; }
              pre { overflow-x: auto; white-space: pre; padding: .8em .95em; border-radius: 7px; background: rgba(127,127,127,.12); }
              code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .92em; }
              :not(pre) > code { padding: .12em .3em; border-radius: 4px; background: rgba(127,127,127,.14); }
              table { border-collapse: collapse; max-width: 100%; display: block; overflow-x: auto; }
              th, td { padding: .35em .65em; border: 1px solid rgba(127,127,127,.35); text-align: left; }
              img { max-width: 100%; height: auto; border-radius: 7px; }
              a { color: #2878d0; }
              summary { cursor: pointer; }
              .katex-display { overflow-x: auto; overflow-y: hidden; padding: .18em 0; }
              .message-preview { display: inline-block; margin-top: .4em; }
            </style>
            <script>window.richPayloadBase64 = '\(encodedConfig)';</script>
            <script src="marked.min.js"></script>
            <script src="purify.min.js"></script>
            <script src="katex/katex.min.js"></script>
            <script src="math-normalizer.js"></script>
            <script src="math-delimiters.js"></script>
            <script src="rich-renderer.js" defer></script>
            </head><body><main id="conversation"></main></body></html>
            """
        }

        private func synchronizeItems(in webView: WKWebView) {
            let delta = renderState.update(currentItems)
            guard !delta.isEmpty else { return }

            let itemValues = delta.changedItems.map(itemPayload)
            var message: [String: Any] = ["items": itemValues, "remove": delta.removedIDs]
            if let order = delta.order { message["order"] = order }
            guard let json = try? JSONSerialization.data(withJSONObject: message) else { return }
            let base64 = json.base64EncodedString()
            webView.evaluateJavaScript("window.applyConversationDeltaFromBase64('\(base64)')") { _, error in
                if let error { NSLog("AICenter transcript update failed: %@", error.localizedDescription) }
            }
        }

        private func itemPayload(_ item: HistoryItem) -> [String: Any] {
            let searchText = [item.displayText, item.aggregatedOutput ?? "", item.command ?? "",
                              item.previewUrl ?? "", item.mcpAppResourceUri ?? "", item.mcpAppUi?.resourceUri ?? ""]
                .joined(separator: "\n")
            let assetURL = Self.htmlReference(in: searchText).flatMap(workspaceAssetURL)
            let nativePreview = [item.previewUrl, item.mcpAppResourceUri, item.mcpAppUi?.resourceUri]
                .compactMap { $0 }
                .contains { $0.range(of: #"\.html?(?:[?#].*)?$"#, options: [.regularExpression, .caseInsensitive]) != nil }
            let images = item.content?.compactMap { part -> [String: String]? in
                guard let source = part.imageSource else { return nil }
                return ["src": source, "alt": part.alt ?? part.text ?? ""]
            } ?? []

            return [
                "id": item.id,
                "type": item.type,
                "text": item.displayText,
                "images": images,
                "command": item.command ?? "命令",
                "output": item.aggregatedOutput ?? "",
                "previewAssetURL": assetURL?.absoluteString as Any? ?? NSNull(),
                "hasNativePreview": nativePreview,
            ]
        }

        private static func htmlReference(in text: String) -> String? {
            guard let range = text.range(of: #"(?:file://[^\s)<>]+|[^\s)<>]+)\.html?(?:[?#][^\s)<>]*)?"#,
                                                 options: [.regularExpression, .caseInsensitive]) else { return nil }
            return String(text[range]).trimmingCharacters(in: CharacterSet(charactersIn: "`<>.,;"))
        }
    }
}
