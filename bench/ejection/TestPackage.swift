// swift-tools-version: 6.0
import PackageDescription

// Copied into a fresh temporary directory by run.py. No mount implementation,
// disk utility launcher, SQLite database or compression archive is linked.
let package = Package(
    name: "EjectionTests",
    platforms: [.macOS(.v15)],
    targets: [
        .target(name: "SmartDiskKit"),
        .target(name: "Development", dependencies: ["SmartDiskKit"]),
        .target(name: "Builds", dependencies: ["SmartDiskKit"]),
        .target(name: "Databases", dependencies: ["SmartDiskKit"]),
        .target(name: "GoCaches", dependencies: ["SmartDiskKit", "Builds"]),
        .target(name: "RustCaches", dependencies: ["SmartDiskKit", "Builds"]),
        .target(name: "SmartDiskEngine", dependencies: [
            "SmartDiskKit", "Development", "Builds", "Databases", "GoCaches", "RustCaches"
        ]),
        .target(name: "ImageStore"),
        .target(name: "LocalTransport"),
        .target(name: "VolumeSupport", dependencies: ["ImageStore", "LocalTransport"]),
        .executableTarget(name: "EjectProbe", dependencies: [
            "SmartDiskKit", "SmartDiskEngine", "VolumeSupport", "ImageStore", "LocalTransport"
        ])
    ]
)
