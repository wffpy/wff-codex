import SwiftUI
import AICenterCore
import AICenterMacModel

@main
struct AICenterMacApp: App {
    @StateObject private var model = MacAppModel()

    var body: some Scene {
        WindowGroup("AICenter") {
            ContentView(model: model)
                .frame(minWidth: 980, minHeight: 620)
        }
        WindowGroup("AICenter", id: "aicenter-thread", for: String.self) { $threadID in
            ThreadWindow(threadID: threadID)
                .frame(minWidth: 980, minHeight: 620)
        }
    }
}

private struct ThreadWindow: View {
    @StateObject private var model: MacAppModel

    init(threadID: String?) {
        _model = StateObject(wrappedValue: MacAppModel(initialThreadID: threadID))
    }

    var body: some View {
        ContentView(model: model)
    }
}
