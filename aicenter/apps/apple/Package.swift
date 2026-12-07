// swift-tools-version: 5.8
import PackageDescription

let package = Package(
    name: "AICenterApple",
    platforms: [.macOS(.v13)],
    products: [
        .library(name: "AICenterCore", targets: ["AICenterCore"]),
        .executable(name: "AICenterMacSmoke", targets: ["AICenterMacSmoke"]),
        .executable(name: "AICenterMacApp", targets: ["AICenterMacApp"]),
    ],
    targets: [
        .target(name: "AICenterCore"),
        .executableTarget(name: "AICenterMacSmoke", dependencies: ["AICenterCore"]),
        .executableTarget(name: "AICenterMacApp", dependencies: ["AICenterCore"], path: "MacApp"),
    ]
)
