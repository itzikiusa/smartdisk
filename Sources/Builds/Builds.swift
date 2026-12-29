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
        "node_modules", ".build", "deriveddata", "vendor",
        ".pnpm-store", ".gradle", "pods", "build", "dist"
    ]
    private let artifacts: Set<String> = ["dylib", "o", "a", "so", "class", "jar", "wasm"]

    public func matches(_ path: FilePath) -> Bool {
        artifacts.contains(path.suffix) || path.folders.contains(where: directories.contains)
            || path.inGoCache || path.inRustCache
    }
}

// The generic fallback must cover every language cache to keep disabled
// build files from appearing in Development as ordinary source.
package extension FilePath {
    private var inCargoHome: Bool { folders.last == ".cargo" || folders.last == "cargo-home" }

    var isCargoCredential: Bool {
        inCargoHome && (name == "credentials" || name == "credentials.toml")
    }

    var isCargoSetting: Bool {
        isCargoCredential || (inCargoHome && (name == "config" || name == "config.toml"))
    }

    var inGoCache: Bool {
        if folders.contains("go-build") { return true }
        return zip(folders, folders.dropFirst()).contains { parent, child in
            parent == "pkg" && child == "mod"
        }
    }

    var inRustCache: Bool {
        if suffix == "rlib" || suffix == "rmeta" { return true }
        for (index, folder) in folders.enumerated() {
            if folder == "target" || folder == "cargo-shared-build" { return true }
            if (folder == ".cargo" || folder == "cargo-home"), index + 1 < folders.count,
               folders[index + 1] == "registry" || folders[index + 1] == "git" { return true }
            // SmartDisk isolates compiler intermediates by project. Avoid
            // claiming unrelated directories called "intermediates".
            if folder == "cargo", index + 2 < folders.count, folders[index + 2] == "intermediates" {
                let id = folders[index + 1].utf8
                if id.count == 32 && id.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) {
                    return true
                }
            }
        }
        return false
    }
}
