import SmartDiskKit

public struct Development: StorageExtension {
    public init() {}
    public let id = "development"
    public let title = "Development files"
    public let detail = "Source code, project settings and documentation"
    public let symbol = "chevron.left.forwardslash.chevron.right"
    public let volumeID: UInt32? = 1
    public let blockBytes = 16 * 1024
    public let codec = Codec.lzbitmap

    private let suffixes: Set<String> = [
        "c", "cpp", "cc", "h", "hh", "hpp", "m", "mm", "rs", "go", "swift", "blood", "java", "kt", "cs",
        "html", "css", "scss", "svelte", "vue", "ts", "tsx", "js", "jsx", "mjs", "cjs", "py",
        "sh", "zsh", "rb", "php", "lua", "dart", "zig", "scala", "proto", "graphql", "sql",
        "xml", "json", "jsonc", "toml", "yaml", "yml", "ini", "plist", "lock", "md", "rst"
    ]

    public func matches(_ path: FilePath) -> Bool {
        suffixes.contains(path.suffix) ||
            ["makefile", "dockerfile", "go.mod", "go.sum", "package.swift", "cmakelists.txt"].contains(path.name)
    }
}
