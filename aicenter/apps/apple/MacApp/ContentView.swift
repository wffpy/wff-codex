import AppKit
import SwiftUI
import WebKit
import AICenterCore
import AICenterMacModel

struct ContentView: View {
    @ObservedObject var model: MacAppModel
    @State private var addMenuPresented = false
    @State private var approvalMenuPresented = false
    @State private var modelMenuPresented = false
    @State private var approvalMode = "Approve for me"
    @State private var preview: PreviewPresentation?
    @State private var collapsedProjectIDs: Set<String> = []
    @State private var renameProjectID: String?
    @State private var renameThreadID: String?
    @State private var editTitle = ""
    @State private var deleteProjectID: String?
    @State private var deleteThreadID: String?
    @State private var goalEditorPresented = false
    @State private var skillRecorderPresented = false
    @State private var sketchPresented = false
    @State private var modelSettingsPresented = false
    @Environment(\.openWindow) private var openWindow

    private var isRenaming: Bool { renameProjectID != nil || renameThreadID != nil }
    private var isConfirmingProjectRemoval: Bool { deleteProjectID != nil }
    private var isConfirmingThreadDeletion: Bool { deleteThreadID != nil }

    var body: some View {
        NavigationSplitView {
            VStack(spacing: 0) {
                HStack {
                    Button("新聊天") { model.startNewChat() }
                        .buttonStyle(.borderedProminent)
                    Spacer()
                    Button("模型") { modelSettingsPresented = true }
                        .buttonStyle(.borderless)
                    Button("登出") { Task { await model.signOut() } }
                        .buttonStyle(.borderless)
                }
                .padding(12)
                List(selection: Binding(
                    get: { model.selectedThread },
                    set: { id in Task { await model.selectThread(id) } }
                )) {
                    if !pinnedThreads.isEmpty {
                        Section("Pinned") {
                            ForEach(pinnedThreads) { thread in
                                chatRow(thread)
                            }
                        }
                    }
                    Section("项目") {
                        ForEach(sortedProjects) { project in
                            DisclosureGroup(
                                isExpanded: Binding(
                                    get: { !collapsedProjectIDs.contains(project.id) },
                                    set: { expanded in
                                        if expanded { collapsedProjectIDs.remove(project.id) }
                                        else { collapsedProjectIDs.insert(project.id) }
                                    }
                                ),
                                content: {
                                    ForEach(sortedThreads.filter { $0.projectID == project.id && !model.isThreadPinned($0.id) }) { thread in
                                        chatRow(thread)
                                    }
                                },
                                label: {
                                    HStack(spacing: 8) {
                                        Image(systemName: "folder")
                                            .foregroundStyle(.secondary)
                                        Text(project.title).lineLimit(1)
                                        Spacer(minLength: 4)
                                        Button {
                                            renameProjectID = project.id
                                            editTitle = project.title
                                        } label: { Image(systemName: "pencil") }
                                            .buttonStyle(.plain)
                                            .help("Edit project")
                                        Menu { projectMenu(project) } label: {
                                            Image(systemName: "ellipsis")
                                                .frame(width: 24, height: 24)
                                        }
                                        .menuStyle(.borderlessButton)
                                        .help("Project actions")
                                    }
                                }
                            )
                            .contextMenu {
                                projectMenu(project)
                            }
                        }
                    }
                    Section("聊天") {
                        ForEach(sortedThreads.filter { $0.projectID == nil && !model.isThreadPinned($0.id) }) { thread in
                            chatRow(thread)
                        }
                    }
                    if !model.archivedThreads.isEmpty {
                        Section("已归档") {
                            ForEach(model.archivedThreads) { thread in
                                chatRow(thread, archived: true)
                            }
                        }
                    }
                }
                .navigationTitle("AICenter")
            }
            .frame(minWidth: 270)
        } detail: {
            VStack(spacing: 0) {
                HStack {
                    Text(model.threads.first(where: { $0.id == model.selectedThread })?.title
                         ?? model.archivedThreads.first(where: { $0.id == model.selectedThread })?.title
                         ?? "新聊天")
                        .font(.headline)
                    Spacer()
                    Text(model.status).foregroundStyle(.secondary).font(.caption)
                }.padding()
                Divider()
                ScrollView {
                    ConversationRichContentView(
                        items: model.projection.orderedItems,
                        gatewayBaseURL: model.gatewayBaseURL,
                        threadID: model.selectedThread,
                        workspace: model.selectedWorkspace,
                        workspaceAssetURL: { model.workspaceAssetURL($0) },
                        onPreviewAsset: { url in preview = PreviewPresentation(url: url) },
                        onPreviewItem: { itemID in
                            guard let item = model.projection.orderedItems.first(where: { $0.id == itemID }) else { return }
                            Task {
                                guard let target = await model.previewTarget(for: item) else { return }
                                if target.kind == "file" {
                                    preview = PreviewPresentation(url: target.url)
                                } else {
                                    NSWorkspace.shared.open(target.url)
                                }
                            }
                        }
                    )
                    .frame(maxWidth: 860, alignment: .leading)
                    .padding(24)
                }
                ComposerView(
                    model: model,
                    addMenuPresented: $addMenuPresented,
                    approvalMenuPresented: $approvalMenuPresented,
                    modelMenuPresented: $modelMenuPresented,
                    approvalMode: $approvalMode,
                    onGoal: { goalEditorPresented = true },
                    onSketch: { sketchPresented = true },
                    onRecordSkill: { skillRecorderPresented = true }
                )
            }
        }
        .task { await model.load() }
        .overlay {
            if model.requiresLogin {
                LoginGate(model: model)
            }
        }
        .sheet(item: $preview) { presentation in
            HTMLPreviewSheet(url: presentation.url)
        }
        .sheet(isPresented: $modelSettingsPresented) { ModelSettingsSheet(model: model) }
        .sheet(isPresented: $goalEditorPresented) { GoalEditorSheet(model: model) }
        .sheet(isPresented: $skillRecorderPresented) { SkillRecorderSheet(model: model) }
        .sheet(isPresented: $sketchPresented) { SketchSheet(model: model) }
        .alert(renameProjectID == nil ? "重命名 Chat" : "编辑 Project", isPresented: Binding(
            get: { isRenaming },
            set: { if !$0 { renameProjectID = nil; renameThreadID = nil } }
        )) {
            TextField("名称", text: $editTitle)
            Button("取消", role: .cancel) { renameProjectID = nil; renameThreadID = nil }
            Button("保存") {
                let title = editTitle.trimmingCharacters(in: .whitespacesAndNewlines)
                if let id = renameProjectID { Task { await model.renameProject(id, title: title) } }
                if let id = renameThreadID { Task { await model.renameThread(id, title: title) } }
                renameProjectID = nil
                renameThreadID = nil
            }.disabled(editTitle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        }
        .confirmationDialog("移除 Project？聊天会保留并移到独立列表，工作区文件不会删除。", isPresented: Binding(
            get: { isConfirmingProjectRemoval }, set: { if !$0 { deleteProjectID = nil } }
        ), titleVisibility: .visible) {
            Button("移除 Project", role: .destructive) {
                if let id = deleteProjectID { Task { await model.removeProject(id) } }
                deleteProjectID = nil
            }
            Button("取消", role: .cancel) { deleteProjectID = nil }
        }
        .confirmationDialog("永久删除 Chat？Codex 对话记录和独立聊天的工作区文件将被删除；Project 共享目录文件会保留。", isPresented: Binding(
            get: { isConfirmingThreadDeletion }, set: { if !$0 { deleteThreadID = nil } }
        ), titleVisibility: .visible) {
            Button("永久删除", role: .destructive) {
                if let id = deleteThreadID { Task { await model.deleteThread(id) } }
                deleteThreadID = nil
            }
            Button("取消", role: .cancel) { deleteThreadID = nil }
        }
    }

    private var sortedProjects: [ProjectSummary] {
        model.projects.sorted { model.isProjectPinned($0.id) && !model.isProjectPinned($1.id) }
    }

    private var sortedThreads: [ThreadSummary] {
        model.threads.sorted { model.isThreadPinned($0.id) && !model.isThreadPinned($1.id) }
    }

    private var pinnedThreads: [ThreadSummary] {
        model.threads.filter { model.isThreadPinned($0.id) }
    }

    @ViewBuilder
    private func chatRow(_ thread: ThreadSummary, archived: Bool = false) -> some View {
        Label {
            HStack(spacing: 8) {
                Text(thread.title)
                    .lineLimit(1)
                    .fontWeight(model.isThreadUnread(thread.id) ? .semibold : .regular)
                Spacer(minLength: 4)
                if model.isThreadUnread(thread.id) {
                    Circle()
                        .fill(Color.accentColor)
                        .frame(width: 8, height: 8)
                        .accessibilityLabel("Unread")
                }
            }
        } icon: {
            Image(systemName: thread.status == "running" ? "circle.fill" : "message")
        }
        .tag(Optional(thread.id))
        .contextMenu {
            if archived { archivedThreadMenu(thread) }
            else { threadMenu(thread) }
        }
    }

    @ViewBuilder
    private func projectMenu(_ project: ProjectSummary) -> some View {
        Button(model.isProjectPinned(project.id) ? "Unpin" : "Pin", systemImage: "pin") {
            model.toggleProjectPin(project.id)
        }
        Button("Edit", systemImage: "gearshape") {
            renameProjectID = project.id
            editTitle = project.title
        }
        Button("Archive chats", systemImage: "archivebox") {
            Task { await model.archiveProjectChats(project.id) }
        }
        Divider()
        Button("Remove project", systemImage: "xmark", role: .destructive) { deleteProjectID = project.id }
    }

    @ViewBuilder
    private func threadMenu(_ thread: ThreadSummary) -> some View {
        Button("Rename", systemImage: "pencil") {
            renameThreadID = thread.id
            editTitle = thread.title
        }
        Button(model.isThreadPinned(thread.id) ? "Unpin" : "Pin", systemImage: "pin") { model.toggleThreadPin(thread.id) }
        Button(model.isThreadUnread(thread.id) ? "Mark as read" : "Mark as unread", systemImage: "eye") {
            model.toggleThreadUnread(thread.id)
        }
        if thread.projectID != nil {
            Button("脱离项目", systemImage: "folder") { Task { await model.moveThread(thread.id, projectID: nil) } }
        }
        Menu("Branch chat") {
            Button("Branch without prompt") { Task { await model.branchThread(thread.id) } }
        }
        Menu("Copy") {
            Button("Copy title") { copyToPasteboard(thread.title) }
            Button("Copy chat ID") { copyToPasteboard(thread.id) }
        }
        Button("Open in new window", systemImage: "macwindow") { openWindow(id: "aicenter-thread", value: thread.id) }
        Divider()
        Button("Archive", systemImage: "archivebox") { Task { await model.archiveThread(thread.id, archived: true) } }
        Button("Permanently delete", systemImage: "trash", role: .destructive) { deleteThreadID = thread.id }
    }

    @ViewBuilder
    private func archivedThreadMenu(_ thread: ThreadSummary) -> some View {
        Button("Unarchive", systemImage: "tray.and.arrow.up") { Task { await model.archiveThread(thread.id, archived: false) } }
        Button("Permanently delete", systemImage: "trash", role: .destructive) { deleteThreadID = thread.id }
    }

    private func copyToPasteboard(_ value: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(value, forType: .string)
    }
}

private struct ComposerView: View {
    @ObservedObject var model: MacAppModel
    @Binding var addMenuPresented: Bool
    @Binding var approvalMenuPresented: Bool
    @Binding var modelMenuPresented: Bool
    @Binding var approvalMode: String
    let onGoal: () -> Void
    let onSketch: () -> Void
    let onRecordSkill: () -> Void

    private var canSend: Bool {
        !model.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !model.draftAttachments.isEmpty
    }

    var body: some View {
        VStack(spacing: 0) {
            if addMenuPresented {
                AddMenuView(model: model, onDismiss: { addMenuPresented = false }, onGoal: onGoal,
                            onSketch: onSketch, onRecordSkill: onRecordSkill)
                    .padding(.horizontal, 18)
                    .padding(.bottom, 8)
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            }

            VStack(spacing: 0) {
                if !model.draftAttachments.isEmpty {
                    ScrollView(.horizontal) {
                        HStack(spacing: 8) {
                            ForEach(model.draftAttachments) { attachment in
                                AttachmentPreview(attachment: attachment) {
                                    model.removeAttachment(attachment.id)
                                }
                            }
                        }
                        .padding(.horizontal, 14)
                        .padding(.top, 10)
                    }
                    .frame(height: 76)
                }
                if let taskMode = model.taskMode {
                    HStack(spacing: 6) {
                        Text(taskMode.capitalized)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Button { model.selectTaskMode(nil) } label: { Image(systemName: "xmark.circle.fill") }
                            .buttonStyle(.plain)
                            .foregroundStyle(.tertiary)
                            .help("Clear task mode")
                        Spacer()
                    }
                    .padding(.horizontal, 18)
                    .padding(.top, 8)
                }
                ZStack(alignment: .topLeading) {
                    TextEditor(text: $model.draft)
                        .font(.system(size: 17))
                        .scrollContentBackground(.hidden)
                        .padding(.horizontal, 18)
                        .padding(.top, 8)
                        .frame(height: 56)

                    if model.draft.isEmpty {
                        Text("Work with Codex")
                            .font(.system(size: 17))
                            .foregroundStyle(.secondary.opacity(0.58))
                            .padding(.horizontal, 23)
                            .padding(.top, 14)
                            .allowsHitTesting(false)
                    }
                }

                HStack(spacing: 12) {
                    Button {
                        withAnimation(.easeOut(duration: 0.15)) { addMenuPresented.toggle() }
                    } label: {
                        Image(systemName: "plus")
                            .font(.system(size: 20, weight: .medium))
                            .frame(width: 38, height: 38)
                            .background(addMenuPresented ? Color.primary.opacity(0.06) : .clear)
                            .clipShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .help("Add files, folders, or tools")

                    Button {
                        approvalMenuPresented.toggle()
                    } label: {
                        Text(approvalMode)
                            .font(.system(size: 16))
                            .foregroundStyle(.secondary)
                    }
                    .buttonStyle(.plain)
                    .popover(isPresented: $approvalMenuPresented, arrowEdge: .bottom) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text("Approval")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .padding(.horizontal, 8)
                            ComposerOptionRow(title: "Approve for me", selected: approvalMode == "Approve for me") {
                                approvalMode = "Approve for me"
                                approvalMenuPresented = false
                            }
                            ComposerOptionRow(title: "Ask every time", selected: approvalMode == "Ask every time") {
                                approvalMode = "Ask every time"
                                approvalMenuPresented = false
                            }
                        }
                        .padding(10)
                        .frame(width: 220)
                    }

                    Spacer(minLength: 12)

                    Button {
                        modelMenuPresented.toggle()
                    } label: {
                        HStack(spacing: 4) {
                            Text("6 Luna")
                                .foregroundStyle(.primary)
                            Text("Extra High")
                                .foregroundStyle(.secondary)
                        }
                        .font(.system(size: 16))
                    }
                    .buttonStyle(.plain)
                    .popover(isPresented: $modelMenuPresented, arrowEdge: .bottom) {
                        VStack(alignment: .leading, spacing: 10) {
                            Text("Model")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            Button {
                                modelMenuPresented = false
                            } label: {
                                HStack {
                                    Text("6 Luna")
                                    Spacer()
                                    Text("Extra High").foregroundStyle(.secondary)
                                    Image(systemName: "checkmark").foregroundStyle(.tint)
                                }
                            }
                            .buttonStyle(.plain)
                            Divider()
                            Picker("Profile", selection: $model.profile) {
                                Text("code").tag("code")
                                Text("ops").tag("ops")
                                Text("survey").tag("survey")
                            }
                            .disabled(model.selectedThread != nil)
                            .pickerStyle(.menu)
                        }
                        .padding(14)
                        .frame(width: 280)
                    }

                    Button {
                        addMenuPresented = false
                        Task { await model.send() }
                    } label: {
                        Image(systemName: "arrow.up")
                            .font(.system(size: 18, weight: .semibold))
                            .foregroundStyle(.white)
                            .frame(width: 42, height: 42)
                            .background(canSend ? Color.accentColor : Color.gray.opacity(0.65))
                            .clipShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .disabled(!canSend)
                    .keyboardShortcut(.return, modifiers: [])
                    .help("Send message")
                }
                .padding(.horizontal, 14)
                .padding(.bottom, 6)
            }
            .background(Color(nsColor: .textBackgroundColor))
            .clipShape(RoundedRectangle(cornerRadius: 22, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 22, style: .continuous)
                    .stroke(Color.primary.opacity(0.10), lineWidth: 1)
            }
            .shadow(color: .black.opacity(0.08), radius: 12, y: 3)
            .padding(.horizontal, 18)
            .padding(.vertical, 12)
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .zIndex(2)
    }
}

private struct AttachmentPreview: View {
    let attachment: ChatAttachment
    let onRemove: () -> Void

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Group {
                if attachment.isImage, let image = NSImage(data: attachment.data) {
                    Image(nsImage: image)
                        .resizable()
                        .scaledToFill()
                } else {
                    VStack(spacing: 4) {
                        Image(systemName: "doc")
                            .font(.system(size: 20))
                            .foregroundStyle(.secondary)
                        Text(attachment.name)
                            .font(.system(size: 9))
                            .lineLimit(2)
                            .multilineTextAlignment(.center)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(Color.secondary.opacity(0.08))
                }
            }
            .frame(width: 72, height: 58)
            .clipped()
            .clipShape(RoundedRectangle(cornerRadius: 5))

            Button(action: onRemove) {
                Image(systemName: "xmark.circle.fill")
                    .font(.system(size: 15))
                    .symbolRenderingMode(.palette)
                    .foregroundStyle(.white, .black.opacity(0.62))
            }
            .buttonStyle(.plain)
            .offset(x: 4, y: -4)
            .help("Remove attachment")
        }
        .frame(width: 72, height: 64)
        .accessibilityLabel(attachment.name)
    }
}

private struct ComposerOptionRow: View {
    let title: String
    let selected: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack {
                Text(title)
                Spacer()
                if selected { Image(systemName: "checkmark") }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 7)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

private struct AddMenuView: View {
    @ObservedObject var model: MacAppModel
    let onDismiss: () -> Void
    let onGoal: () -> Void
    let onSketch: () -> Void
    let onRecordSkill: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Add")
                .font(.system(size: 16))
                .foregroundStyle(.secondary)
                .padding(.horizontal, 16)
                .padding(.top, 14)
                .padding(.bottom, 8)

            ScrollView {
                VStack(alignment: .leading, spacing: 2) {
                    AddMenuRow(icon: "paperclip", title: "Files and folders") {
                        model.chooseFilesAndFolders()
                        onDismiss()
                    }
                    AddMenuRow(icon: "target", title: "Goal", detail: "Set a goal to keep pursuing", disabled: model.selectedThread == nil, action: onGoal)
                    AddMenuRow(icon: "lightbulb", title: "Plan mode", detail: model.planMode ? "Turn plan mode off" : "Turn plan mode on") {
                        Task { await model.togglePlanMode() }
                        onDismiss()
                    }
                    AddMenuRow(icon: "record.circle", title: "Record a skill", disabled: model.selectedThread == nil, action: onRecordSkill)
                    AddMenuRow(icon: "scribble.variable", title: "Sketch", detail: "Draw a sketch", action: onSketch)

                    Text("Plugins")
                        .font(.system(size: 16))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 16)
                        .padding(.top, 14)
                        .padding(.bottom, 6)

                    AddMenuRow(icon: "doc.text.fill", tint: .blue, title: "Documents", detail: "Create and edit documents") { model.selectTaskMode("documents"); onDismiss() }
                    AddMenuRow(icon: "doc.richtext.fill", tint: .pink, title: "PDF", detail: "Read, create, and verify PDFs") { model.selectTaskMode("pdf"); onDismiss() }
                    AddMenuRow(icon: "tablecells.fill", tint: .green, title: "Spreadsheets", detail: "Create and edit spreadsheets") { model.selectTaskMode("spreadsheets"); onDismiss() }
                }
                .padding(.bottom, 10)
            }
        }
        .frame(maxWidth: .infinity)
        .frame(height: 390)
        .background(Color(nsColor: .textBackgroundColor))
        .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 18, style: .continuous)
                .stroke(Color.primary.opacity(0.10), lineWidth: 1)
        }
        .shadow(color: .black.opacity(0.14), radius: 18, y: 8)
    }
}

private struct AddMenuRow: View {
    let icon: String
    var tint: Color = .secondary
    let title: String
    var detail: String?
    var disabled = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 12) {
                Image(systemName: icon)
                    .font(.system(size: 17, weight: .medium))
                    .foregroundStyle(disabled ? Color.secondary.opacity(0.45) : tint)
                    .frame(width: 22)
                Text(title)
                    .font(.system(size: 16))
                    .foregroundStyle(disabled ? .tertiary : .primary)
                if let detail {
                    Text(detail)
                        .font(.system(size: 15))
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 9)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(disabled)
    }
}

private struct GoalEditorSheet: View {
    @ObservedObject var model: MacAppModel
    @Environment(\.dismiss) private var dismiss
    @State private var objective = ""
    @State private var hasGoal = false
    @State private var error: String?
    @State private var saving = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Goal").font(.headline)
            Text("Set an objective for Codex to keep pursuing in this chat.")
                .font(.callout).foregroundStyle(.secondary)
            TextEditor(text: $objective)
                .frame(minHeight: 100, maxHeight: 180)
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.2)))
            if let error { Text(error).font(.caption).foregroundStyle(.red) }
            HStack {
                if hasGoal {
                    Button("Clear goal", role: .destructive) {
                        Task {
                            do { try await model.clearGoal(); dismiss() }
                            catch { self.error = error.localizedDescription }
                        }
                    }
                }
                Spacer()
                Button("Cancel", role: .cancel) { dismiss() }
                Button("Save") {
                    saving = true
                    Task {
                        do { _ = try await model.setGoal(objective.trimmingCharacters(in: .whitespacesAndNewlines)); dismiss() }
                        catch { self.error = error.localizedDescription; saving = false }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(saving || objective.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(20)
        .frame(width: 440)
        .task {
            do {
                if let goal = try await model.loadGoal() { objective = goal.objective; hasGoal = true }
            } catch { self.error = error.localizedDescription }
        }
    }
}

private struct SkillRecorderSheet: View {
    @ObservedObject var model: MacAppModel
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var description = ""
    @State private var instructions = ""
    @State private var error: String?
    @State private var saving = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Record a skill").font(.headline)
            TextField("Skill name", text: $name)
            TextField("Short description", text: $description)
            TextEditor(text: $instructions)
                .frame(minHeight: 160)
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.2)))
            if let error { Text(error).font(.caption).foregroundStyle(.red) }
            HStack {
                Spacer()
                Button("Cancel", role: .cancel) { dismiss() }
                Button("Save skill") {
                    saving = true
                    Task {
                        do { _ = try await model.recordSkill(name: name, description: description, instructions: instructions); dismiss() }
                        catch { self.error = error.localizedDescription; saving = false }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(saving || name.isEmpty || description.isEmpty || instructions.isEmpty)
            }
        }
        .padding(20)
        .frame(width: 500)
    }
}

private struct SketchDrawing: View {
    let strokes: [[CGPoint]]

    var body: some View {
        Canvas { context, size in
            context.fill(Path(CGRect(origin: .zero, size: size)), with: .color(.white))
            for points in strokes where !points.isEmpty {
                var path = Path()
                path.move(to: points[0])
                for point in points.dropFirst() { path.addLine(to: point) }
                if points.count == 1 { path.addLine(to: points[0].applying(CGAffineTransform(translationX: 0.1, y: 0.1))) }
                context.stroke(path, with: .color(Color(red: 0.13, green: 0.42, blue: 0.31)), style: StrokeStyle(lineWidth: 5, lineCap: .round, lineJoin: .round))
            }
        }
    }
}

private struct SketchSheet: View {
    @ObservedObject var model: MacAppModel
    @Environment(\.dismiss) private var dismiss
    @State private var strokes: [[CGPoint]] = []
    @State private var currentStroke: [CGPoint] = []

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Sketch").font(.headline)
                Spacer()
                Button("Clear") { strokes.removeAll(); currentStroke.removeAll() }
            }
            GeometryReader { geometry in
                SketchDrawing(strokes: strokes + (currentStroke.isEmpty ? [] : [currentStroke]))
                    .contentShape(Rectangle())
                    .gesture(DragGesture(minimumDistance: 0)
                        .onChanged { currentStroke.append($0.location) }
                        .onEnded { _ in
                            if !currentStroke.isEmpty { strokes.append(currentStroke) }
                            currentStroke.removeAll()
                        })
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.25)))
                    .frame(width: geometry.size.width, height: geometry.size.height)
            }
            .aspectRatio(12 / 7, contentMode: .fit)
            HStack {
                Spacer()
                Button("Cancel", role: .cancel) { dismiss() }
                Button("Add to message") { addSketch() }
                    .buttonStyle(.borderedProminent)
                    .disabled(strokes.isEmpty)
            }
        }
        .padding(20)
        .frame(width: 720)
    }

    private func addSketch() {
        let renderer = ImageRenderer(content: SketchDrawing(strokes: strokes).frame(width: 960, height: 560))
        renderer.scale = 1
        guard let tiff = renderer.nsImage?.tiffRepresentation,
              let bitmap = NSBitmapImageRep(data: tiff),
              let png = bitmap.representation(using: .png, properties: [:]) else { return }
        model.addImage(data: png, name: "Sketch.png")
        dismiss()
    }
}

private struct PreviewPresentation: Identifiable {
    let id = UUID()
    let url: URL
}

private struct LoginGate: View {
    @ObservedObject var model: MacAppModel
    @State private var username = ""
    @State private var password = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("登录 AICenter").font(.title2)
            TextField("用户名", text: $username)
                .textFieldStyle(.roundedBorder)
            SecureField("密码", text: $password)
                .textFieldStyle(.roundedBorder)
            Button("登录") { Task { await model.signIn(username: username, password: password) } }
                .buttonStyle(.borderedProminent)
                .disabled(username.trimmingCharacters(in: .whitespaces).isEmpty || password.isEmpty)
            if !model.status.isEmpty {
                Text(model.status).font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(24)
        .frame(maxWidth: 360)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(.background)
    }
}

private struct HTMLPreviewSheet: View {
    let url: URL
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            HTMLFileWebView(url: url)
                .navigationTitle("HTML Preview")
                .toolbar {
                    ToolbarItem(placement: .confirmationAction) {
                        Button("Close") { dismiss() }
                    }
                }
        }
        .frame(minWidth: 720, minHeight: 520)
    }
}

private struct ModelSettingsSheet: View {
    @ObservedObject var model: MacAppModel
    @Environment(\.dismiss) private var dismiss
    @State private var providerID: String?
    @State private var displayName = ""
    @State private var baseURL = ""
    @State private var modelName = ""
    @State private var secret = ""
    @State private var providers: [ModelProviderPublic] = []
    @State private var planner = ""
    @State private var coder = ""
    @State private var fast = ""
    @State private var reviewer = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("模型设置").font(.headline)
            Text("人工聊天固定使用规划档。密钥只保存在这个账号下。")
                .font(.callout).foregroundStyle(.secondary)
            TextField("供应商名称", text: $displayName)
            TextField("接口地址", text: $baseURL)
            TextField("模型", text: $modelName)
            SecureField("密钥，留空则保持", text: $secret)
            tierPicker("规划", selection: $planner)
            tierPicker("批量编码", selection: $coder)
            tierPicker("快速", selection: $fast)
            tierPicker("审查", selection: $reviewer)
            HStack {
                Button("取消") { dismiss() }
                Spacer()
                Button("保存") { Task { await save() } }
                    .buttonStyle(.borderedProminent)
            }
        }
        .padding(16)
        .frame(minWidth: 420)
        .task { await load() }
    }

    private func tierPicker(_ title: String, selection: Binding<String>) -> some View {
        Picker(title, selection: selection) {
            ForEach(providers) { provider in
                Text(provider.displayName).tag(provider.id)
            }
        }
    }

    private func load() async {
        guard let config = try? await model.loadModelConfig() else { return }
        providers = config.providers
        if let first = providers.first {
            providerID = first.id
            displayName = first.displayName
            baseURL = first.baseURL
            modelName = first.model
        }
        planner = config.tiers["tier_planner"]?.primaryProviderID ?? ""
        coder = config.tiers["tier_coder_bulk"]?.primaryProviderID ?? ""
        fast = config.tiers["tier_fast_iot"]?.primaryProviderID ?? ""
        reviewer = config.tiers["tier_reviewer"]?.primaryProviderID ?? ""
    }

    private func save() async {
        await model.saveOwnModel(
            providerID: providerID, displayName: displayName, baseURL: baseURL, modelName: modelName, secret: secret,
            tierProviderIDs: ["tier_planner": planner, "tier_coder_bulk": coder, "tier_fast_iot": fast, "tier_reviewer": reviewer]
        )
        if model.status == "模型已保存" { dismiss() }
    }
}

private struct HTMLFileWebView: NSViewRepresentable {
    let url: URL

    func makeNSView(context: Context) -> WKWebView {
        let webView = WKWebView(frame: .zero)
        webView.load(URLRequest(url: url))
        return webView
    }

    func updateNSView(_ webView: WKWebView, context: Context) {
        if webView.url != url { webView.load(URLRequest(url: url)) }
    }
}
