// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "TgMagicianUI",
    platforms: [
        .macOS(.v13)
    ],
    products: [
        .executable(name: "TgMagicianUI", targets: ["TgMagicianUI"])
    ],
    targets: [
        .executableTarget(
            name: "TgMagicianUI",
            path: "Sources"
        )
    ]
)

