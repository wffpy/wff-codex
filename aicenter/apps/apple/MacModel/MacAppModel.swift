import Combine
import Foundation
import AppKit
import UniformTypeIdentifiers
import AICenterCore

@MainActor
public final class MacAppModel: ObservableObject {
    @Published public private(set) var projects: [ProjectSummary] = []
    @Published public private(set) var threads: [ThreadSummary] = []
    @Published public private(set) var archivedThreads: [ThreadSummary] = []
    @Published public private(set) var selectedThread: String?
    @Published public var draft = ""
    @Published public var profile = "code"
    @Published public var draftAttachments: [ChatAttachment] = []
    @Published public var planMode = false
    @Published public var taskMode: String?
    @Published public private(set) var status = "Connecting"
    @Published public private(set) var requiresLogin = false
    @Published public private(set) var projection = ConversationProjection()
    @Published public private(set) var pinnedProjectIDs: Set<String>
    @Published public private(set) var pinnedThreadIDs: Set<String>
    @Published public private(set) var unreadThreadIDs: Set<String>

    private let client: GatewayServing
    private let defaults: UserDefaults
    private var selectionGeneration = 0
    private var requestedThreadID: String?
    private var activeThreadID: String?
    private var projectionFlushTask: Task<Void, Never>?

    public init(client: GatewayServing? = nil, defaults: UserDefaults? = nil, initialThreadID: String? = nil) {
        let preferences = defaults ?? .standard
        self.client = client ?? GatewayClient()
        self.defaults = preferences
        self.selectedThread = initialThreadID
        self.pinnedProjectIDs = Set(preferences.stringArray(forKey: "aicenter.mac.pinnedProjects") ?? [])
        self.pinnedThreadIDs = Set(preferences.stringArray(forKey: "aicenter.mac.pinnedThreads") ?? [])
        self.unreadThreadIDs = Set(preferences.stringArray(forKey: "aicenter.mac.unreadThreads") ?? [])
    }

    public var gatewayBaseURL: URL {
        (client as? GatewayClient)?.baseURL ?? GatewayClient.defaultBaseURL
    }

    public var selectedWorkspace: String? {
        threads.first(where: { $0.id == selectedThread })?.workspace
            ?? archivedThreads.first(where: { $0.id == selectedThread })?.workspace
    }

    public func workspaceAssetURL(_ reference: String) -> URL? {
        guard let threadID = selectedThread, let workspace = selectedWorkspace else { return nil }
        let trimmed = reference.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let root = URL(fileURLWithPath: workspace, isDirectory: true).standardizedFileURL
        let target: URL
        if let parsed = URLComponents(string: trimmed), parsed.scheme?.lowercased() == "file" {
            guard parsed.host == nil || parsed.host == "" || parsed.host == "localhost" else { return nil }
            target = URL(fileURLWithPath: parsed.path).standardizedFileURL
        } else {
            let pathPart = trimmed.components(separatedBy: CharacterSet(charactersIn: "?#")).first ?? ""
            guard !pathPart.isEmpty,
                  URLComponents(string: pathPart)?.scheme == nil,
                  !pathPart.hasPrefix("//") else { return nil }
            let path = pathPart.hasPrefix("/") ? URL(fileURLWithPath: pathPart) : root.appendingPathComponent(pathPart)
            target = path.standardizedFileURL
        }
        let rootPath = root.path.hasSuffix("/") ? root.path : root.path + "/"
        guard target.path.hasPrefix(rootPath), ["html", "htm"].contains(target.pathExtension.lowercased()) else { return nil }
        let relativePath = String(target.path.dropFirst(rootPath.count))
        guard !relativePath.isEmpty else { return nil }
        return gatewayBaseURL
            .appendingPathComponent("api/v1/threads")
            .appendingPathComponent(threadID)
            .appendingPathComponent("assets")
            .appendingPathComponent(relativePath)
    }

    public func load() async {
        do {
            try await refreshRegistry()
            status = "Online"

            if let selectedThread {
                await selectThread(selectedThread)
            } else if let firstThreadID = threads.first?.id {
                await selectThread(firstThreadID)
            } else {
                startNewChat()
            }
        } catch let GatewayError.server(code, _) where code == 401 {
            requiresLogin = true
            status = "请登录"
        } catch {
            status = error.localizedDescription
        }
    }

    public func signIn(username: String, password: String) async {
        do {
            try await client.login(username: username, password: password)
            requiresLogin = false
            await load()
        } catch {
            requiresLogin = true
            status = error.localizedDescription
        }
    }

    public func signOut() async {
        await client.logout()
        projects = []
        threads = []
        archivedThreads = []
        selectedThread = nil
        projection = ConversationProjection()
        requiresLogin = true
        status = "请登录"
    }

    public func selectThread(_ id: String?) async {
        guard let id else {
            startNewChat()
            return
        }
        if selectedThread == id && (requestedThreadID == id || activeThreadID == id) {
            return
        }
        unreadThreadIDs.remove(id)
        saveSet(unreadThreadIDs, key: "aicenter.mac.unreadThreads")

        if let thread = threads.first(where: { $0.id == id }) {
            profile = thread.profile
            planMode = thread.planMode
        } else if let thread = archivedThreads.first(where: { $0.id == id }) {
            profile = thread.profile
            planMode = thread.planMode
        }
        selectionGeneration += 1
        cancelProjectionFlush()
        let generation = selectionGeneration
        requestedThreadID = id
        activeThreadID = nil
        selectedThread = id
        projection = ConversationProjection()
        client.disconnect()

        do {
            async let detailRequest = client.thread(id)
            async let historyRequest = loadHistory(id)
            let (detail, page) = try await (detailRequest, historyRequest)
            guard isCurrentSelection(id, generation: generation) else { return }

            projection.replace(
                with: page.data,
                epoch: detail.events.last?.streamEpoch ?? 1,
                sequence: detail.events.last?.eventSeq ?? 0
            )
            objectWillChange.send()
            requestedThreadID = nil
            activeThreadID = id
            client.connect(threadID: id, after: projection.lastSeenSequence, epoch: projection.streamEpoch) { [weak self] event in
                Task { @MainActor in
                    guard let self,
                          self.isCurrentSelection(id, generation: generation),
                          self.activeThreadID == id else { return }
                    if self.projection.apply(event) {
                        self.objectWillChange.send()
                    }
                    if self.projection.hasPendingDeltas {
                        self.scheduleProjectionFlush()
                    }
                }
            }
        } catch {
            guard isCurrentSelection(id, generation: generation) else { return }
            requestedThreadID = nil
            status = error.localizedDescription
        }
    }

    public func startNewChat() {
        selectionGeneration += 1
        cancelProjectionFlush()
        requestedThreadID = nil
        activeThreadID = nil
        client.disconnect()
        selectedThread = nil
        projection = ConversationProjection()
        draftAttachments.removeAll()
        planMode = false
        taskMode = nil
    }

    public func chooseFilesAndFolders() {
        let panel = NSOpenPanel()
        panel.title = "Files and folders"
        panel.prompt = "Attach"
        panel.canChooseFiles = true
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = true
        guard panel.runModal() == .OK else { return }
        addAttachments(from: panel.urls)
    }

    public func addImage(data: Data, name: String = "Sketch.png") {
        guard let normalized = normalizedImage(data, name: name) else {
            status = "The image could not be read."
            return
        }
        guard draftAttachments.filter({ $0.isImage }).count < 4,
              draftAttachments.reduce(0, { $0 + $1.data.count }) + normalized.data.count <= 32 * 1024 * 1024 else {
            status = "Attachment limit reached."
            return
        }
        draftAttachments.append(normalized)
    }

    public func removeAttachment(_ id: String) {
        draftAttachments.removeAll { $0.id == id }
    }

    public func selectTaskMode(_ mode: String?) {
        taskMode = mode
    }

    public func togglePlanMode() async {
        let enabled = !planMode
        guard let selectedThread else {
            planMode = enabled
            return
        }
        do {
            try await client.setPlanMode(selectedThread, enabled: enabled)
            planMode = enabled
            threads = threads.map { thread in
                guard thread.id == selectedThread else { return thread }
                return ThreadSummary(id: thread.id, title: thread.title, workspace: thread.workspace,
                                     profile: thread.profile, status: thread.status, archived: thread.archived,
                                     planMode: enabled, projectID: thread.projectID,
                                     automationID: thread.automationID, automationRunID: thread.automationRunID)
            }
        } catch { status = error.localizedDescription }
    }

    public func loadGoal() async throws -> ThreadGoal? {
        guard let selectedThread else { return nil }
        return try await client.goal(selectedThread)
    }

    public func setGoal(_ objective: String) async throws -> ThreadGoal {
        guard let selectedThread else { throw GatewayError.server(400, "Open a chat before setting a goal.") }
        return try await client.setGoal(selectedThread, objective: objective)
    }

    public func clearGoal() async throws {
        guard let selectedThread else { return }
        try await client.clearGoal(selectedThread)
    }

    public func recordSkill(name: String, description: String, instructions: String) async throws -> String {
        guard let selectedThread else { throw GatewayError.server(400, "Open a chat before recording a skill.") }
        return try await client.recordSkill(selectedThread, name: name, description: description, instructions: instructions)
    }

    public func isProjectPinned(_ id: String) -> Bool { pinnedProjectIDs.contains(id) }
    public func isThreadPinned(_ id: String) -> Bool { pinnedThreadIDs.contains(id) }
    public func isThreadUnread(_ id: String) -> Bool { unreadThreadIDs.contains(id) }

    public func toggleProjectPin(_ id: String) {
        if !pinnedProjectIDs.insert(id).inserted { pinnedProjectIDs.remove(id) }
        saveSet(pinnedProjectIDs, key: "aicenter.mac.pinnedProjects")
    }

    public func toggleThreadPin(_ id: String) {
        if !pinnedThreadIDs.insert(id).inserted { pinnedThreadIDs.remove(id) }
        saveSet(pinnedThreadIDs, key: "aicenter.mac.pinnedThreads")
    }

    public func toggleThreadUnread(_ id: String) {
        if !unreadThreadIDs.insert(id).inserted { unreadThreadIDs.remove(id) }
        saveSet(unreadThreadIDs, key: "aicenter.mac.unreadThreads")
    }

    public func renameProject(_ id: String, title: String) async {
        do { try await client.renameProject(id, title: title); try await refreshRegistry() }
        catch { status = error.localizedDescription }
    }

    public func removeProject(_ id: String) async {
        do { try await client.removeProject(id); try await refreshRegistry() }
        catch { status = error.localizedDescription }
    }

    public func archiveProjectChats(_ id: String) async {
        do { try await client.archiveProjectChats(id); try await refreshRegistry() }
        catch { status = error.localizedDescription; try? await refreshRegistry() }
    }

    public func renameThread(_ id: String, title: String) async {
        do { try await client.renameThread(id, title: title); try await refreshRegistry() }
        catch { status = error.localizedDescription }
    }

    public func loadModelConfig() async throws -> ModelConfigResponse {
        try await client.modelConfig()
    }

    public func saveOwnModel(providerID: String?, displayName: String, baseURL: String, modelName: String, secret: String, tierProviderIDs: [String: String]) async {
        do {
            let saved = try await client.saveProvider(id: providerID, displayName: displayName, baseURL: baseURL, model: modelName, secret: secret.isEmpty ? nil : secret)
            var tiers: [String: [String: String?]] = [:]
            for tier in ["tier_planner", "tier_coder_bulk", "tier_fast_iot", "tier_reviewer"] {
                let selected = tierProviderIDs[tier] ?? ""
                tiers[tier] = ["primary": selected.isEmpty ? saved.id : selected, "fallback": nil]
            }
            try await client.saveTiers(tiers)
            status = "模型已保存"
        } catch {
            status = error.localizedDescription
        }
    }

    public func moveThread(_ id: String, projectID: String?) async {
        do { try await client.moveThread(id, projectID: projectID); try await refreshRegistry() }
        catch { status = error.localizedDescription }
    }

    public func archiveThread(_ id: String, archived: Bool) async {
        do {
            try await client.archiveThread(id, archived: archived)
            if archived && selectedThread == id { startNewChat() }
            try await refreshRegistry()
        }
        catch { status = error.localizedDescription }
    }

    public func deleteThread(_ id: String) async {
        do {
            try await client.deleteThread(id)
            if selectedThread == id { startNewChat() }
            try await refreshRegistry()
        } catch { status = error.localizedDescription }
    }

    public func branchThread(_ id: String) async {
        do {
            let child = try await client.branchThread(id)
            try await refreshRegistry()
            await selectThread(child.id)
        } catch { status = error.localizedDescription }
    }

    public func previewTarget(for item: HistoryItem) async -> PreviewTarget? {
        guard let selectedThread else { return nil }
        do { return try await client.preview(threadID: selectedThread, itemID: item.id) }
        catch { status = error.localizedDescription; return nil }
    }

    public func send() async {
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        let attachments = draftAttachments
        let sendPlanMode = planMode
        let sendTaskMode = taskMode
        guard !text.isEmpty || !attachments.isEmpty else { return }
        let sendProfile = selectedThread.flatMap { id in threads.first(where: { $0.id == id })?.profile } ?? profile
        if selectedThread != nil { profile = sendProfile }
        let submittedToDraft = selectedThread == nil
        let submittedGeneration = selectionGeneration
        let existingThreadIDs = Set(threads.map(\.id))
        draft = ""
        draftAttachments.removeAll()
        taskMode = nil

        do {
            let command = try await client.send(text: text, threadID: selectedThread, projectID: nil,
                                                profile: sendProfile, planMode: sendPlanMode,
                                                taskMode: sendTaskMode, attachments: attachments)
            status = command.status == "queued" ? "Queued" : "Online"
            try await refreshRegistry()

            guard submittedToDraft,
                  selectedThread == nil,
                  selectionGeneration == submittedGeneration else { return }
            let newThreadID = command.threadID ?? threads.first(where: { !existingThreadIDs.contains($0.id) })?.id
            if let newThreadID { await selectThread(newThreadID) }
        } catch {
            status = error.localizedDescription
            guard selectionGeneration == submittedGeneration else { return }
            draft = text
            draftAttachments = attachments
            taskMode = sendTaskMode
        }
    }

    private func isCurrentSelection(_ id: String, generation: Int) -> Bool {
        selectedThread == id && selectionGeneration == generation
    }

    private func scheduleProjectionFlush() {
        guard projectionFlushTask == nil else { return }
        projectionFlushTask = Task { [weak self] in
            do {
                try await Task.sleep(nanoseconds: 50_000_000)
            } catch {
                return
            }
            guard let self else { return }
            self.projectionFlushTask = nil
            if self.projection.flushPendingDeltas() { self.objectWillChange.send() }
        }
    }

    private func cancelProjectionFlush() {
        projectionFlushTask?.cancel()
        projectionFlushTask = nil
    }

    private func refreshRegistry() async throws {
        async let projectsRequest = client.projects()
        async let activeThreadsRequest = client.threads()
        async let archivedThreadsRequest = client.archivedThreads()
        let (loadedProjects, loadedThreads, loadedArchived) = try await (projectsRequest, activeThreadsRequest, archivedThreadsRequest)
        projects = loadedProjects
        threads = loadedThreads.filter { $0.archived != true }
        archivedThreads = loadedArchived
        if let selectedThread, let thread = threads.first(where: { $0.id == selectedThread }) {
            planMode = thread.planMode
        } else if let selectedThread, let thread = archivedThreads.first(where: { $0.id == selectedThread }) {
            planMode = thread.planMode
        }
    }

    private func addAttachments(from urls: [URL]) {
        var pending: [ChatAttachment] = []
        var totalBytes = draftAttachments.reduce(0) { $0 + $1.data.count }
        let fileManager = FileManager.default
        for selectedURL in urls {
            let scoped = selectedURL.startAccessingSecurityScopedResource()
            defer { if scoped { selectedURL.stopAccessingSecurityScopedResource() } }
            do {
                let values = try selectedURL.resourceValues(forKeys: [.isDirectoryKey, .isRegularFileKey, .isSymbolicLinkKey])
                var candidates: [(URL, String)] = []
                if values.isDirectory == true {
                    guard let enumerator = fileManager.enumerator(at: selectedURL,
                        includingPropertiesForKeys: [.isRegularFileKey, .isSymbolicLinkKey],
                        options: [.skipsHiddenFiles, .skipsPackageDescendants]) else { continue }
                    for case let child as URL in enumerator {
                        let childValues = try child.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
                        guard childValues.isRegularFile == true, childValues.isSymbolicLink != true else { continue }
                        let prefix = selectedURL.path.hasSuffix("/") ? selectedURL.path : selectedURL.path + "/"
                        let relative = String(child.path.dropFirst(prefix.count))
                        candidates.append((child, "\(selectedURL.lastPathComponent)/\(relative)"))
                    }
                } else if values.isRegularFile == true, values.isSymbolicLink != true {
                    candidates.append((selectedURL, selectedURL.lastPathComponent))
                }
                for (url, relativePath) in candidates {
                    guard draftAttachments.count + pending.count < 20 else { break }
                    let type = UTType(filenameExtension: url.pathExtension)
                    let mimeType = type?.preferredMIMEType ?? "application/octet-stream"
                    var data = try Data(contentsOf: url, options: [.mappedIfSafe])
                    var name = url.lastPathComponent
                    var outputType = mimeType
                    if mimeType.hasPrefix("image/") && !["image/png", "image/jpeg", "image/webp"].contains(mimeType) {
                        guard let converted = normalizedImage(data, name: name) else { continue }
                        data = converted.data
                        name = converted.name
                        outputType = converted.mimeType
                    }
                    let imageCount = draftAttachments.filter(\.isImage).count + pending.filter(\.isImage).count
                    let sizeLimit = outputType.hasPrefix("image/") ? 6 * 1024 * 1024 : 8 * 1024 * 1024
                    if data.isEmpty || data.count > sizeLimit || totalBytes + data.count > 32 * 1024 * 1024 { continue }
                    if outputType.hasPrefix("image/") && imageCount >= 4 { continue }
                    totalBytes += data.count
                    pending.append(ChatAttachment(name: name, mimeType: outputType, relativePath: relativePath, data: data))
                }
            } catch {
                status = error.localizedDescription
            }
        }
        draftAttachments.append(contentsOf: pending)
    }

    private func normalizedImage(_ data: Data, name: String) -> ChatAttachment? {
        if let image = NSImage(data: data),
           let tiff = image.tiffRepresentation,
           let bitmap = NSBitmapImageRep(data: tiff),
           let png = bitmap.representation(using: .png, properties: [:]) {
            let basename = URL(fileURLWithPath: name).deletingPathExtension().lastPathComponent
            return ChatAttachment(name: "\(basename).png", mimeType: "image/png", data: png)
        }
        return nil
    }

    private func saveSet(_ values: Set<String>, key: String) {
        defaults.set(values.sorted(), forKey: key)
    }

    private func loadHistory(_ id: String) async throws -> HistoryResponse {
        var retry = 0
        while true {
            do {
                return try await client.history(id, cursor: nil)
            } catch {
                guard retry < 6, isRetryableHistoryError(error) else { throw error }
                let delayMilliseconds = min(250 * (1 << retry), 2_000)
                retry += 1
                try await Task.sleep(nanoseconds: UInt64(delayMilliseconds) * 1_000_000)
            }
        }
    }

    private func isRetryableHistoryError(_ error: Error) -> Bool {
        guard let error = error as? GatewayError,
              case let .server(code, _) = error else { return false }
        return code == 502
    }
}
