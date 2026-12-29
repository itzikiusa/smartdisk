// swift-tools-version: 6.0
import PackageDescription
import Foundation

let engine = ProcessInfo.processInfo.environment["SMARTDISK_ENGINE"] ?? "blood"
precondition(["blood", "rust"].contains(engine), "SMARTDISK_ENGINE must be blood or rust")
let archive = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .appendingPathComponent(".build/\(engine)/libsmartblocks.a").path

let package = Package(
    name: "SmartDisk",
    platforms: [.macOS(.v15)],
    products: [
        .executable(name: "SmartDisk", targets: ["SmartDisk"]),
        .executable(name: "smartdisk-volume", targets: ["VolumeCLI"]),
        .executable(name: "smartdisk-inspect", targets: ["Inspect"])
    ],
    targets: [
        .target(name: "SmartDiskKit"),
        .target(name: "ImageStore", cSettings: engine == "rust" ? [.define("SD_RUST_ENGINE")] : [], linkerSettings: [
            .unsafeFlags([archive]), .linkedLibrary("sqlite3"), .linkedLibrary("compression")
        ]),
        .target(name: "VolumeSupport"),
        .target(name: "LocalTransport"),
        .executableTarget(name: "VolumeCLI", dependencies: [
            "ImageStore", "VolumeSupport", "LocalTransport", "SmartDiskEngine", "SmartDiskKit"
        ]),
        .testTarget(name: "SmartDiskUITests", dependencies: ["SmartDisk", "SmartDiskKit", "SmartDiskEngine"]),
        .target(name: "Development", dependencies: ["SmartDiskKit"]),
        .target(name: "Builds", dependencies: ["SmartDiskKit"]),
        .target(name: "GoCaches", dependencies: ["SmartDiskKit", "Builds"]),
        .target(name: "RustCaches", dependencies: ["SmartDiskKit", "Builds"]),
        .target(name: "Databases", dependencies: ["SmartDiskKit"]),
        .target(name: "SmartDiskEngine", dependencies: [
            "SmartDiskKit", "Development", "Builds", "GoCaches", "RustCaches", "Databases"
        ]),
        .executableTarget(name: "SmartDisk", dependencies: ["SmartDiskEngine", "SmartDiskKit"]),
        .executableTarget(name: "Inspect", dependencies: ["SmartDiskEngine", "SmartDiskKit"]),
        .testTarget(name: "SmartDiskTests", dependencies: ["SmartDiskKit", "SmartDiskEngine", "ImageStore"])
    ]
)
