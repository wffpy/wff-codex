import Combine
import XCTest
import AICenterCore
@testable import AICenterMacModel

@MainActor
final class MacAppModelTests: XCTestCase {
    func testHistoryLoadPublishesProjectionUpdate() async {
        let gateway = StubGateway(threads: [thread("first")], histories: ["first": history("first-item", "first history")])
        let model = MacAppModel(client: gateway)
        var changeCount = 0
        let subscription = model.objectWillChange.sink { changeCount += 1 }

        await model.selectThread("first")

        XCTAssertGreaterThanOrEqual(changeCount, 3)
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["first history"])
        withExtendedLifetime(subscription) {}
    }

    func testHistoryRetriesTransientNativeThreadStartupFailures() async {
        let gateway = StubGateway(
            threads: [thread("new-thread")],
            histories: ["new-thread": history("answer-1", "ready")],
            historyFailuresRemaining: ["new-thread": 2]
        )
        let model = MacAppModel(client: gateway)

        await model.selectThread("new-thread")

        XCTAssertEqual(gateway.historyCallCounts["new-thread"], 3)
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["ready"])
        XCTAssertEqual(gateway.connectedThreadIDs, ["new-thread"])
    }

    func testHistoryDecodesStringAndStructuredContentParts() throws {
        let data = Data(#"{"item":{"id":"mixed-content","type":"agentMessage","content":["plain segment",{"type":"text","text":"structured segment","text_elements":[]}],"startedAtMs":1},"turnId":"turn-1"}"#.utf8)

        let entry = try JSONDecoder().decode(HistoryEntry.self, from: data)

        XCTAssertEqual(entry.item?.displayText, "plain segment\nstructured segment")
    }

    func testImageContentPartsDecodeURLAndBase64Data() throws {
        let data = Data(#"[{"type":"image","image_url":"https://example.test/image.png","alt":"remote"},{"type":"input_image","data":"aGVsbG8=","mime_type":"image/png","alt":"inline"}]"#.utf8)

        let parts = try JSONDecoder().decode([ContentPart].self, from: data)

        XCTAssertEqual(parts[0].imageSource, "https://example.test/image.png")
        XCTAssertEqual(parts[0].alt, "remote")
        XCTAssertEqual(parts[1].imageSource, "data:image/png;base64,aGVsbG8=")
        XCTAssertEqual(parts[1].alt, "inline")
    }

    func testArchivedThreadFlagDecodesIntegerAndBoolean() throws {
        let integer = Data(#"{"id":"archived-int","title":"Archived","workspace":"/tmp/chat","profile":"code","status":"idle","archived":1}"#.utf8)
        let boolean = Data(#"{"id":"archived-bool","title":"Active","workspace":"/tmp/chat","profile":"code","status":"idle","archived":false}"#.utf8)

        XCTAssertTrue(try JSONDecoder().decode(ThreadSummary.self, from: integer).archived)
        XCTAssertFalse(try JSONDecoder().decode(ThreadSummary.self, from: boolean).archived)
    }

    func testInstalledAppDefaultsToConfiguredLocalGateway() {
        let expected = ProcessInfo.processInfo.environment["AICENTER_GATEWAY_URL"] ?? "http://127.0.0.1:18787"
        XCTAssertEqual(GatewayClient.defaultBaseURL.absoluteString, expected)
        XCTAssertEqual(GatewayClient().baseURL.absoluteString, expected)
    }

    func testWorkspaceHTMLReferencesAreScopedToSelectedWorkspace() async {
        let workspaceThread = ThreadSummary(id: "first", title: "First", workspace: "/tmp/aicenter rich content", profile: "code", status: "idle")
        let model = MacAppModel(client: StubGateway(threads: [workspaceThread]))

        await model.load()

        XCTAssertEqual(model.selectedThread, "first")
        XCTAssertEqual(model.selectedWorkspace, "/tmp/aicenter rich content")
        XCTAssertEqual(model.workspaceAssetURL("reports/result.html")?.lastPathComponent, "result.html")
        XCTAssertEqual(model.workspaceAssetURL("file:///tmp/aicenter%20rich%20content/index.htm#top")?.lastPathComponent, "index.htm")
        XCTAssertNil(model.workspaceAssetURL("../outside.html"))
        XCTAssertNil(model.workspaceAssetURL("https://example.test/page.html"))
    }

    func testTranscriptRenderStateOnlyEmitsChangedItemsAndOrderChanges() {
        let first = HistoryItem(id: "first", type: "agentMessage", text: "one")
        let second = HistoryItem(id: "second", type: "agentMessage", text: "two")
        var state = TranscriptRenderState()

        let initial = state.update([first, second])
        XCTAssertEqual(initial.changedItems.map(\.id), ["first", "second"])
        XCTAssertEqual(initial.order, ["first", "second"])
        XCTAssertTrue(initial.removedIDs.isEmpty)

        let streamed = HistoryItem(id: "second", type: "agentMessage", text: "two more")
        let delta = state.update([first, streamed])
        XCTAssertEqual(delta.changedItems.map(\.id), ["second"])
        XCTAssertNil(delta.order)
        XCTAssertTrue(delta.removedIDs.isEmpty)

        let reordered = state.update([streamed, first])
        XCTAssertTrue(reordered.changedItems.isEmpty)
        XCTAssertEqual(reordered.order, ["second", "first"])

        let removed = state.update([streamed])
        XCTAssertTrue(removed.changedItems.isEmpty)
        XCTAssertEqual(removed.removedIDs, ["first"])
        XCTAssertEqual(removed.order, ["second"])
    }

    func testProjectionBatchesStreamingDeltasUntilFlush() {
        let projection = ConversationProjection()
        projection.replace(with: [HistoryEntry(item: HistoryItem(id: "answer", type: "agentMessage", text: "hello"))])

        XCTAssertFalse(projection.apply(delta(threadID: "first", itemID: "answer", text: " world")))
        XCTAssertFalse(projection.apply(delta(threadID: "first", itemID: "answer", text: "!")))
        XCTAssertTrue(projection.hasPendingDeltas)
        XCTAssertEqual(projection.items["answer"]?.displayText, "hello")

        XCTAssertTrue(projection.flushPendingDeltas())
        XCTAssertFalse(projection.hasPendingDeltas)
        XCTAssertEqual(projection.items["answer"]?.displayText, "hello world!")
        XCTAssertFalse(projection.flushPendingDeltas())
    }

    func testPinsAndUnreadStatePersistBetweenModelInstances() {
        let suiteName = "AICenterMacModelTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let first = MacAppModel(client: StubGateway(threads: []), defaults: defaults)
        first.toggleProjectPin("project")
        first.toggleThreadPin("thread")
        first.toggleThreadUnread("thread")

        let second = MacAppModel(client: StubGateway(threads: []), defaults: defaults)
        XCTAssertTrue(second.isProjectPinned("project"))
        XCTAssertTrue(second.isThreadPinned("thread"))
        XCTAssertTrue(second.isThreadUnread("thread"))

        second.toggleThreadUnread("thread")
        XCTAssertFalse(second.isThreadUnread("thread"))
    }

    func testProjectAndChatMenuActionsReachGateway() async {
        let project = ProjectSummary(id: "project", title: "Project", workspace: "/tmp/project")
        let existing = ThreadSummary(id: "thread", title: "Thread", workspace: "/tmp/thread", profile: "code", status: "idle", projectID: "project")
        let gateway = StubGateway(threads: [existing], projects: [project])
        let model = MacAppModel(client: gateway)

        await model.load()
        await model.renameProject("project", title: "Renamed project")
        await model.archiveProjectChats("project")
        await model.renameThread("thread", title: "Renamed chat")
        await model.moveThread("thread", projectID: nil)
        await model.archiveThread("thread", archived: true)
        await model.archiveThread("thread", archived: false)
        await model.branchThread("thread")
        await model.deleteThread("thread")
        await model.removeProject("project")

        XCTAssertEqual(gateway.projectRenames.map(\.0), ["project"])
        XCTAssertEqual(gateway.projectRenames.map(\.1), ["Renamed project"])
        XCTAssertEqual(gateway.archivedProjectIDs, ["project"])
        XCTAssertEqual(gateway.threadRenames.map(\.0), ["thread"])
        XCTAssertEqual(gateway.threadRenames.map(\.1), ["Renamed chat"])
        XCTAssertEqual(gateway.threadMoves.map(\.0), ["thread"])
        XCTAssertNil(gateway.threadMoves.first?.1)
        XCTAssertEqual(gateway.threadArchiveChanges.map(\.1), [true, false])
        XCTAssertEqual(gateway.branchedThreadIDs, ["thread"])
        XCTAssertEqual(gateway.deletedThreadIDs, ["thread"])
        XCTAssertEqual(gateway.removedProjectIDs, ["project"])
    }

    func testReasoningItemsAreFilteredFromHistoryAndLiveEvents() async {
        let gateway = StubGateway(
            threads: [thread("first")],
            histories: ["first": HistoryResponse(data: [
                HistoryEntry(item: HistoryItem(id: "reasoning-1", type: "reasoning", text: "private reasoning")),
                HistoryEntry(item: HistoryItem(id: "answer-1", type: "agentMessage", text: "visible answer")),
            ])]
        )
        let model = MacAppModel(client: gateway)

        await model.selectThread("first")
        let reasoningEvent = NativeEvent(
            threadID: "first",
            streamEpoch: 1,
            eventSeq: 1,
            kind: "native",
            payload: EventPayload(method: "item/started", params: EventParams(item: HistoryItem(id: "reasoning-2", type: "reasoning", text: "more private reasoning")))
        )
        gateway.eventHandlers["first"]?(reasoningEvent)
        try? await Task.sleep(nanoseconds: 20_000_000)

        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["visible answer"])
        XCTAssertFalse(model.projection.items.values.contains(where: { $0.type == "reasoning" }))
    }

    func testLoadOpensFirstThreadAndItsHistory() async {
        let gateway = StubGateway(threads: [thread("first")], histories: ["first": history("first-message", "first history")])
        let model = MacAppModel(client: gateway)

        await model.load()

        XCTAssertEqual(model.status, "Online")
        XCTAssertEqual(model.selectedThread, "first")
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["first history"])
        XCTAssertEqual(gateway.connectedThreadIDs, ["first"])
    }

    func testSwitchingThreadsLoadsNewHistoryAndIgnoresOldSocketEvents() async {
        let gateway = StubGateway(
            threads: [thread("first"), thread("second")],
            histories: [
                "first": history("shared-item", "first history"),
                "second": history("shared-item", "second history"),
            ]
        )
        let model = MacAppModel(client: gateway)

        await model.selectThread("first")
        let oldSocket = gateway.eventHandlers["first"]
        await model.selectThread("second")
        oldSocket?(delta(threadID: "first", itemID: "shared-item", text: " stale"))
        try? await Task.sleep(nanoseconds: 20_000_000)

        XCTAssertEqual(model.selectedThread, "second")
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["second history"])
        XCTAssertEqual(gateway.connectedThreadIDs, ["first", "second"])
        XCTAssertEqual(gateway.disconnectCount, 2)
    }

    func testStartingNewChatClearsHistoryAndDisconnectsSocket() async {
        let gateway = StubGateway(threads: [thread("first")], histories: ["first": history("first-item", "history")])
        let model = MacAppModel(client: gateway)

        await model.selectThread("first")
        let oldSocket = gateway.eventHandlers["first"]
        model.startNewChat()
        oldSocket?(NativeEvent(
            threadID: "first",
            streamEpoch: 1,
            eventSeq: 1,
            kind: "native",
            payload: EventPayload(method: "item/started", params: EventParams(item: HistoryItem(id: "late-item", type: "agentMessage", text: "late")))
        ))
        try? await Task.sleep(nanoseconds: 20_000_000)

        XCTAssertNil(model.selectedThread)
        XCTAssertTrue(model.projection.orderedItems.isEmpty)
        XCTAssertEqual(gateway.disconnectCount, 2)
        XCTAssertEqual(gateway.connectedThreadIDs, ["first"])
    }

    func testSendingFromNewChatSelectsAndOpensCreatedThread() async {
        let createdThread = thread("created")
        let gateway = StubGateway(
            threads: [],
            details: ["created": ThreadDetail(thread: createdThread)],
            histories: ["created": history("created-item", "created history")],
            command: CommandRecord(id: "command", text: "hello", status: "queued", threadID: "created")
        )
        let model = MacAppModel(client: gateway)
        model.draft = "  hello  "

        await model.send()

        XCTAssertEqual(gateway.sentTexts, ["hello"])
        XCTAssertEqual(gateway.sentThreadIDs, [nil])
        XCTAssertEqual(model.selectedThread, "created")
        XCTAssertEqual(model.threads.map(\.id), ["created"])
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["created history"])
        XCTAssertEqual(gateway.connectedThreadIDs, ["created"])
    }

    func testExistingThreadAlwaysSendsWithItsFrozenProfile() async {
        let existing = ThreadSummary(id: "survey-thread", title: "Survey", workspace: "/tmp/survey", profile: "survey", status: "idle")
        let gateway = StubGateway(
            threads: [existing],
            histories: ["survey-thread": history("survey-item", "survey history")],
            command: CommandRecord(id: "command", text: "inspect", status: "queued", threadID: "survey-thread")
        )
        let model = MacAppModel(client: gateway)
        await model.load()
        XCTAssertEqual(model.profile, "survey")
        model.profile = "code"
        model.draft = "inspect"

        await model.send()

        XCTAssertEqual(model.profile, "survey")
        XCTAssertEqual(gateway.sentProfiles, ["survey"])
        XCTAssertEqual(model.selectedThread, "survey-thread")
    }

    func testNewChatSendDoesNotOverrideASelectionMadeWhileSending() async {
        let gateway = StubGateway(
            threads: [thread("existing")],
            histories: ["existing": history("existing-item", "existing history")],
            sendDelay: 100_000_000,
            command: CommandRecord(id: "command", text: "hello", status: "queued", threadID: "created")
        )
        let model = MacAppModel(client: gateway)
        model.draft = "hello"
        let sendTask = Task { await model.send() }
        try? await Task.sleep(nanoseconds: 10_000_000)

        await model.selectThread("existing")
        await sendTask.value

        XCTAssertEqual(model.selectedThread, "existing")
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["existing history"])
        XCTAssertEqual(gateway.connectedThreadIDs, ["existing"])
    }

    func testLateHistoryResponseCannotReplaceMoreRecentSelection() async {
        let gateway = StubGateway(
            threads: [thread("slow"), thread("fast")],
            histories: [
                "slow": history("slow-item", "slow history"),
                "fast": history("fast-item", "fast history"),
            ],
            detailDelays: ["slow": 100_000_000]
        )
        let model = MacAppModel(client: gateway)
        let slowSelection = Task { await model.selectThread("slow") }
        try? await Task.sleep(nanoseconds: 10_000_000)

        await model.selectThread("fast")
        await slowSelection.value

        XCTAssertEqual(model.selectedThread, "fast")
        XCTAssertEqual(model.projection.orderedItems.map(\.displayText), ["fast history"])
        XCTAssertEqual(gateway.connectedThreadIDs, ["fast"])
    }

    private func thread(_ id: String) -> ThreadSummary {
        ThreadSummary(id: id, title: id, workspace: "/tmp/\(id)", profile: "code", status: "idle")
    }

    private func history(_ id: String, _ text: String) -> HistoryResponse {
        HistoryResponse(data: [HistoryEntry(item: HistoryItem(id: id, type: "agentMessage", text: text))])
    }

    private func delta(threadID: String, itemID: String, text: String) -> NativeEvent {
        NativeEvent(
            threadID: threadID,
            streamEpoch: 1,
            eventSeq: 1,
            kind: "native",
            payload: EventPayload(method: "item/agentMessage/delta", params: EventParams(itemId: itemID, delta: text))
        )
    }
}

private final class StubGateway: GatewayServing, @unchecked Sendable {
    var availableProjects: [ProjectSummary]
    var availableThreads: [ThreadSummary]
    var availableArchivedThreads: [ThreadSummary]
    var details: [String: ThreadDetail]
    var histories: [String: HistoryResponse]
    var detailDelays: [String: UInt64]
    var historyFailuresRemaining: [String: Int]
    let sendDelay: UInt64
    let command: CommandRecord
    private(set) var connectedThreadIDs: [String] = []
    private(set) var disconnectCount = 0
    private(set) var sentTexts: [String] = []
    private(set) var sentThreadIDs: [String?] = []
    private(set) var sentProfiles: [String] = []
    private(set) var historyCallCounts: [String: Int] = [:]
    private(set) var eventHandlers: [String: @Sendable (NativeEvent) -> Void] = [:]
    private(set) var projectRenames: [(String, String)] = []
    private(set) var archivedProjectIDs: [String] = []
    private(set) var removedProjectIDs: [String] = []
    private(set) var threadRenames: [(String, String)] = []
    private(set) var threadMoves: [(String, String?)] = []
    private(set) var threadArchiveChanges: [(String, Bool)] = []
    private(set) var deletedThreadIDs: [String] = []
    private(set) var branchedThreadIDs: [String] = []

    init(
        threads: [ThreadSummary],
        projects: [ProjectSummary] = [],
        archivedThreads: [ThreadSummary] = [],
        details: [String: ThreadDetail] = [:],
        histories: [String: HistoryResponse] = [:],
        detailDelays: [String: UInt64] = [:],
        historyFailuresRemaining: [String: Int] = [:],
        sendDelay: UInt64 = 0,
        command: CommandRecord = CommandRecord(id: "command", text: "", status: "queued")
    ) {
        self.availableProjects = projects
        self.availableThreads = threads
        self.availableArchivedThreads = archivedThreads
        self.details = details.merging(Dictionary(uniqueKeysWithValues: threads.map { ($0.id, ThreadDetail(thread: $0)) })) { explicit, _ in explicit }
        self.histories = histories
        self.detailDelays = detailDelays
        self.historyFailuresRemaining = historyFailuresRemaining
        self.sendDelay = sendDelay
        self.command = command
    }

    func login(username: String, password: String) async throws {}

    func projects() async throws -> [ProjectSummary] { availableProjects }
    func threads() async throws -> [ThreadSummary] { availableThreads }
    func archivedThreads() async throws -> [ThreadSummary] { availableArchivedThreads }

    func renameProject(_ id: String, title: String) async throws { projectRenames.append((id, title)) }
    func archiveProjectChats(_ id: String) async throws { archivedProjectIDs.append(id) }
    func removeProject(_ id: String) async throws { removedProjectIDs.append(id) }
    func renameThread(_ id: String, title: String) async throws { threadRenames.append((id, title)) }
    func moveThread(_ id: String, projectID: String?) async throws { threadMoves.append((id, projectID)) }

    func archiveThread(_ id: String, archived: Bool) async throws {
        threadArchiveChanges.append((id, archived))
        if archived, let thread = availableThreads.first(where: { $0.id == id }) {
            availableThreads.removeAll { $0.id == id }
            availableArchivedThreads.append(ThreadSummary(id: thread.id, title: thread.title, workspace: thread.workspace,
                                                          profile: thread.profile, status: thread.status, archived: true,
                                                          projectID: thread.projectID))
        } else if !archived, let thread = availableArchivedThreads.first(where: { $0.id == id }) {
            availableArchivedThreads.removeAll { $0.id == id }
            availableThreads.append(ThreadSummary(id: thread.id, title: thread.title, workspace: thread.workspace,
                                                   profile: thread.profile, status: thread.status, projectID: thread.projectID))
        }
    }

    func deleteThread(_ id: String) async throws {
        deletedThreadIDs.append(id)
        availableThreads.removeAll { $0.id == id }
        availableArchivedThreads.removeAll { $0.id == id }
    }

    func branchThread(_ id: String) async throws -> ThreadSummary {
        branchedThreadIDs.append(id)
        let child = ThreadSummary(id: "branch-\(id)", title: "Branch of \(id)", workspace: "/tmp/branch-\(id)", profile: "code", status: "idle")
        availableThreads.append(child)
        details[child.id] = ThreadDetail(thread: child)
        histories[child.id] = HistoryResponse(data: [])
        return child
    }

    func thread(_ id: String) async throws -> ThreadDetail {
        if let delay = detailDelays[id] { try await Task.sleep(nanoseconds: delay) }
        return details[id]!
    }

    func history(_ id: String, cursor: String?) async throws -> HistoryResponse {
        historyCallCounts[id, default: 0] += 1
        if let remaining = historyFailuresRemaining[id], remaining > 0 {
            historyFailuresRemaining[id] = remaining - 1
            throw GatewayError.server(502, "native history is not ready")
        }
        return histories[id] ?? HistoryResponse(data: [])
    }

    func send(text: String, threadID: String?, projectID: String?, profile: String) async throws -> CommandRecord {
        if sendDelay > 0 { try await Task.sleep(nanoseconds: sendDelay) }
        sentTexts.append(text)
        sentThreadIDs.append(threadID)
        sentProfiles.append(profile)
        if let newThreadID = command.threadID, !availableThreads.contains(where: { $0.id == newThreadID }) {
            let newThread = ThreadSummary(id: newThreadID, title: text, workspace: "/tmp/\(newThreadID)", profile: profile, status: "queued")
            availableThreads.append(newThread)
            details[newThreadID] = ThreadDetail(thread: newThread)
        }
        return CommandRecord(id: command.id, text: text, status: command.status, threadID: command.threadID)
    }

    func connect(threadID: String, after: Int, epoch: Int, onEvent: @escaping @Sendable (NativeEvent) -> Void) {
        connectedThreadIDs.append(threadID)
        eventHandlers[threadID] = onEvent
    }

    func disconnect() { disconnectCount += 1 }
}
