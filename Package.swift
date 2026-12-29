// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "SmartDisk",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "SmartDisk", targets: ["SmartDisk"]),
        .executable(name: "smartdisk-inspect", targets: ["Inspect"])
    ],
    targets: [
        .target(name: "SmartDiskKit"),
        .target(name: "Development", dependencies: ["SmartDiskKit"]),
        .target(name: "Builds", dependencies: ["SmartDiskKit"]),
        .target(name: "Databases", dependencies: ["SmartDiskKit"]),
        .target(name: "SmartDiskEngine", dependencies: ["SmartDiskKit", "Development", "Builds", "Databases"]),
        .executableTarget(name: "SmartDisk", dependencies: ["SmartDiskEngine", "SmartDiskKit"]),
        .executableTarget(name: "Inspect", dependencies: ["SmartDiskEngine", "SmartDiskKit"]),
        .testTarget(name: "SmartDiskTests", dependencies: ["SmartDiskKit", "SmartDiskEngine"])
    ]
)
