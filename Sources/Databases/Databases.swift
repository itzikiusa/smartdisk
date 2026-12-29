import SmartDiskKit

public struct Databases: StorageExtension {
    public init() {}
    public let id = "databases"
    public let title = "Databases and logs"
    public let detail = "SQLite files, database dumps, JSONL and application logs"
    public let symbol = "cylinder.split.1x2"
    public let codec = Codec.lzfse

    private let suffixes: Set<String> = [
        "db", "sqlite", "sqlite3", "db3", "duckdb", "dump", "log", "jsonl", "ndjson", "wal", "sst", "ibd"
    ]

    public func matches(_ path: FilePath) -> Bool {
        suffixes.contains(path.suffix) ||
            ["-wal", "-shm", "-journal"].contains(where: path.name.hasSuffix) ||
            (path.name.contains(".log.") && !path.suffix.isEmpty && path.suffix.allSatisfy(\.isNumber))
    }
}
