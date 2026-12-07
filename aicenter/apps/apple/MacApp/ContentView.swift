import SwiftUI
import AICenterCore

@MainActor
final class MacAppModel: ObservableObject {
    @Published var projects: [ProjectSummary] = []
    @Published var threads: [ThreadSummary] = []
    @Published var selectedThread: String?
    @Published var draft = ""
    @Published var profile = "code"
    @Published var status = "Connecting"
    @Published var projection = ConversationProjection()
    let client = GatewayClient()

    func load() async {
        do {
            async let p = client.projects()
            async let t = client.threads()
            projects = try await p
            threads = try await t
            status = "Online"
            if selectedThread == nil { selectedThread = threads.first?.id }
            if let selectedThread { await open(selectedThread) }
        } catch { status = error.localizedDescription }
    }

    func open(_ id: String) async {
        selectedThread = id
        projection = ConversationProjection()
        do {
            let detail = try await client.thread(id)
            let page = try await client.history(id)
            projection.replace(with: page.data, epoch: detail.events.last?.streamEpoch ?? 1, sequence: detail.events.last?.eventSeq ?? 0)
            client.connect(threadID: id, after: projection.lastSeenSequence, epoch: projection.streamEpoch) { [weak self] event in
                Task { @MainActor in self?.projection.apply(event); self?.objectWillChange.send() }
            }
        } catch { status = error.localizedDescription }
    }

    func send() async {
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        draft = ""
        do {
            let command = try await client.send(text: text, threadID: selectedThread, profile: profile)
            status = command.status == "queued" ? "Queued" : "Online"
            threads = try await client.threads()
        } catch { status = error.localizedDescription }
    }
}

struct ContentView: View {
    @ObservedObject var model: MacAppModel

    var body: some View {
        NavigationSplitView {
            List(selection: $model.selectedThread) {
                Button("新聊天") { model.selectedThread = nil; model.projection = ConversationProjection() }
                    .buttonStyle(.borderedProminent)
                Section("项目") {
                    ForEach(model.projects) { project in
                        DisclosureGroup(project.title) {
                            ForEach(model.threads.filter { $0.projectID == project.id }) { thread in
                                Text(thread.title).tag(Optional(thread.id))
                            }
                        }
                    }
                }
                Section("聊天") {
                    ForEach(model.threads.filter { $0.projectID == nil }) { thread in
                        Label(thread.title, systemImage: thread.status == "running" ? "circle.fill" : "message")
                            .tag(Optional(thread.id))
                    }
                }
            }
            .navigationTitle("AICenter")
            .frame(minWidth: 270)
        } detail: {
            VStack(spacing: 0) {
                HStack {
                    Text(model.threads.first(where: { $0.id == model.selectedThread })?.title ?? "新聊天")
                        .font(.headline)
                    Spacer()
                    Text(model.status).foregroundStyle(.secondary).font(.caption)
                }.padding()
                Divider()
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 18) {
                        ForEach(model.projection.orderedItems) { item in
                            MessageView(item: item)
                        }
                    }.frame(maxWidth: 860, alignment: .leading).padding(24)
                }
                Divider()
                HStack(alignment: .bottom) {
                    VStack(alignment: .leading) {
                        TextEditor(text: $model.draft).frame(minHeight: 60, maxHeight: 140)
                        Picker("Profile", selection: $model.profile) {
                            Text("code").tag("code"); Text("ops").tag("ops"); Text("survey").tag("survey")
                        }.pickerStyle(.menu).frame(width: 150)
                    }
                    Button { Task { await model.send() } } label: { Image(systemName: "arrow.up.circle.fill").font(.title) }
                        .keyboardShortcut(.return, modifiers: [])
                }.padding(14)
            }
        }
        .task { await model.load() }
    }
}

struct MessageView: View {
    let item: HistoryItem
    var body: some View {
        Group {
            if item.type == "userMessage" {
                Text(item.displayText).padding(12).background(.quaternary).clipShape(RoundedRectangle(cornerRadius: 8)).frame(maxWidth: .infinity, alignment: .trailing)
            } else if item.type == "commandExecution" {
                DisclosureGroup(item.command ?? "命令") { Text(item.aggregatedOutput ?? "").font(.system(.body, design: .monospaced)).textSelection(.enabled) }
            } else {
                Text(item.displayText).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }
}
