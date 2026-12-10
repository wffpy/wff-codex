// swift-tools-version: 5.8
import PackageDescription

let package = Package(
    name: "AICenterApple",
    platforms: [.macOS(.v13)],
    products: [
        .library(name: "AICenterCore", targets: ["AICenterCore"]),
        .library(name: "AICenterMacModel", targets: ["AICenterMacModel"]),
        .executable(name: "AICenterMacSmoke", targets: ["AICenterMacSmoke"]),
        .executable(name: "AICenterMacApp", targets: ["AICenterMacApp"]),
    ],
    targets: [
        .target(name: "AICenterCore"),
        .target(name: "AICenterMacModel", dependencies: ["AICenterCore"], path: "MacModel"),
        .testTarget(name: "AICenterMacModelTests", dependencies: ["AICenterCore", "AICenterMacModel"]),
        .executableTarget(name: "AICenterMacSmoke", dependencies: ["AICenterCore"]),
        .executableTarget(
            name: "AICenterMacApp",
            dependencies: ["AICenterCore", "AICenterMacModel"],
            path: "MacApp",
            resources: [.copy("Resources")]
        ),
    ]
)
