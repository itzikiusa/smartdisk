import SmartDiskKit

public struct Builds: StorageExtension {
    public init() {}
    public let id = "builds"
    public let title = "Dependencies and duplicated builds"
    public let detail = "Cargo targets, Go caches, node_modules and build outputs"
    public let symbol = "shippingbox"
    public let codec = Codec.lzbitmap
    public let volumeID: UInt32? = 2
    public let blockBytes = 64 * 1024
    public let sharesBlocks = true

    private let directories: Set<String> = [
        "target", "node_modules", ".build", "deriveddata", "go-build", "vendor", "cargo-shared-build",
        ".pnpm-store", ".gradle", "pods", "build", "dist"
    ]
    private let artifacts: Set<String> = ["rlib", "rmeta", "dylib", "o", "a", "so", "class", "jar", "wasm"]

    public func matches(_ path: FilePath) -> Bool {
        if artifacts.contains(path.suffix) || path.folders.contains(where: directories.contains) { return true }
        return zip(path.folders, path.folders.dropFirst()).contains { a, b in
            (a == "pkg" && b == "mod") || (a == ".cargo" && ["registry", "git"].contains(b))
        }
    }
}
