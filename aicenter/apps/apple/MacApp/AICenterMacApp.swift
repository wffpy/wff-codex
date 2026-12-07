import SwiftUI
import AICenterCore

@main
struct AICenterMacApp: App {
    @StateObject private var model = MacAppModel()

    var body: some Scene {
        WindowGroup("AICenter") {
            ContentView(model: model)
                .frame(minWidth: 980, minHeight: 620)
        }
    }
}
