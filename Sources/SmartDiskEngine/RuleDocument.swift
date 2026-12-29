import CoreFoundation
import Darwin
import Foundation
import SmartDiskKit

/// The user-facing interchange format names codecs and block sizes explicitly.
/// It is independent of the Swift Codable representation used for app state.
public extension StorageRules {
    static let maximumDocumentBytes = 1_048_576

    func document() throws -> Data {
        try RuleDocument.encode(validated())
    }

    init(document: Data) throws {
        let candidate = try RuleDocument.decode(document).validated()
        // An imported compact document must also fit when saved with IDs,
        // normalized patterns and indentation by the editor.
        _ = try RuleDocument.encode(candidate)
        self = candidate
    }

    /// Take one bounded snapshot. Never open a FIFO in blocking mode or follow
    /// a document symlink. Recheck the selected file before using the snapshot.
    static func readDocument(at url: URL) throws -> StorageRules {
        let unreadable = DocumentError("Choose a readable, local JSON file. Symbolic links and placeholders are unsupported.")
        guard accepts(url), !url.hasDirectoryPath else { throw unreadable }
        var selected = stat()
        guard lstat(url.path, &selected) == 0, selected.st_mode & S_IFMT == S_IFREG,
              selected.st_flags & UInt32(SF_DATALESS) == 0 else { throw unreadable }
        let fd = Darwin.open(url.path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW)
        guard fd >= 0 else { throw unreadable }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var volume = statfs()
        guard fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0 else { throw unreadable }
        func unchanged(_ info: stat) -> Bool {
            info.st_dev == selected.st_dev && info.st_ino == selected.st_ino &&
                info.st_mode & S_IFMT == S_IFREG && info.st_size == selected.st_size &&
                info.st_flags & UInt32(SF_DATALESS) == 0 &&
                info.st_ctimespec.tv_sec == selected.st_ctimespec.tv_sec &&
                info.st_ctimespec.tv_nsec == selected.st_ctimespec.tv_nsec &&
                info.st_mtimespec.tv_sec == selected.st_mtimespec.tv_sec &&
                info.st_mtimespec.tv_nsec == selected.st_mtimespec.tv_nsec
        }
        let changed = DocumentError("The selected rules file changed. Choose it again.")
        var current = stat()
        guard fstat(fd, &current) == 0, unchanged(current) else { throw changed }
        guard current.st_size <= Int64(maximumDocumentBytes) else { throw DocumentError.tooLarge }
        var bytes = Data()
        while let part = try handle.read(upToCount: maximumDocumentBytes + 1 - bytes.count), !part.isEmpty {
            bytes.append(part)
            guard bytes.count <= maximumDocumentBytes else { throw DocumentError.tooLarge }
        }
        guard Int64(bytes.count) == selected.st_size, fstat(fd, &current) == 0, unchanged(current),
              lstat(url.path, &current) == 0, unchanged(current) else { throw changed }
        return try StorageRules(document: bytes)
    }
}

private struct DocumentError: LocalizedError {
    let errorDescription: String?
    init(_ text: String) { errorDescription = text }
    static let tooLarge = DocumentError("The rules document must fit in 1 MiB, including exported formatting.")
}

private enum RuleDocument {
    typealias Fields = [String: Any]

    static func encode(_ settings: StorageRules) throws -> Data {
        let entries: [Fields] = settings.rules.map { rule in
            var entry: Fields = ["id": rule.id.uuidString, "patterns": rule.patterns]
            if let path = rule.folder { entry["folder"] = path }
            if let policy = rule.policy {
                entry["action"] = "volume"
                entry["extension"] = policy.extensionID
                entry["codec"] = policy.codec.name
                entry["blockKiB"] = policy.blockBytes / 1024
                if let setting = policy.deduplicateOverride { entry["deduplicate"] = setting }
            } else {
                entry["action"] = "native"
            }
            return entry
        }
        var bytes = try JSONSerialization.data(withJSONObject: ["version": 1, "rules": entries] as Fields,
                                               options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
        bytes.append(10)
        guard bytes.count <= StorageRules.maximumDocumentBytes else { throw DocumentError.tooLarge }
        return bytes
    }

    static func decode(_ bytes: Data) throws -> StorageRules {
        guard bytes.count <= StorageRules.maximumDocumentBytes else { throw DocumentError.tooLarge }
        guard !bytes.contains(0), String(data: bytes, encoding: .utf8) != nil,
              let object = try? JSONSerialization.jsonObject(with: bytes),
              let fields = object as? Fields, Set(fields.keys) == ["version", "rules"],
              let entries = fields["rules"] as? [Fields] else {
            throw DocumentError("Expected a UTF-8 JSON object containing only version and a rules array.")
        }
        guard integer(fields["version"]) == 1 else {
            throw DocumentError("Unsupported rules document version. Choose a version 1 document.")
        }
        // Foundation coalesces duplicate JSON keys. This flat format has
        // exactly two object levels, so every separator outside a string must
        // correspond to one retained field. Reject ambiguous input.
        guard fieldCount(bytes) == fields.count + entries.reduce(0, { $0 + $1.count }) else {
            throw DocumentError("The document contains duplicate fields or unexpected nested objects.")
        }
        return StorageRules(rules: try entries.enumerated().map { index, row in
            try decodeRule(row, number: index + 1)
        })
    }

    private static func decodeRule(_ row: Fields, number: Int) throws -> StorageRule {
        func invalid(_ reason: String) -> DocumentError { DocumentError("Rule \(number) \(reason)") }
        guard let patterns = row["patterns"] as? [String], let action = row["action"] as? String else {
            throw invalid("needs an array of suffixes in patterns and an explicit action.")
        }
        var allowed: Set<String> = ["id", "patterns", "folder", "action"]
        let policy: StoragePolicy?
        switch action {
        case "native": policy = nil
        case "volume":
            allowed.formUnion(["extension", "codec", "blockKiB", "deduplicate"])
            guard let id = row["extension"] as? String,
                  let name = row["codec"] as? String,
                  let codec = Codec.allCases.first(where: { $0.name == name.lowercased() }),
                  let kib = integer(row["blockKiB"]), (4...128).contains(kib), kib.nonzeroBitCount == 1 else {
                throw invalid("needs an extension, a supported codec name and a blockKiB value of 4, 8, 16, 32, 64 or 128.")
            }
            var deduplicate: Bool?
            if let value = row["deduplicate"] {
                // NSNumber also bridges 0 and 1 to Bool. Only true/false are valid.
                guard let boolean = value as? NSNumber, CFGetTypeID(boolean) == CFBooleanGetTypeID() else {
                    throw invalid("needs true or false for deduplicate.")
                }
                deduplicate = boolean.boolValue
            }
            policy = StoragePolicy(extensionID: id, codec: codec, blockBytes: kib * 1024, deduplicate: deduplicate)
        default: throw invalid("needs an action of native or volume.")
        }
        guard Set(row.keys).isSubset(of: allowed) else {
            throw invalid("contains unexpected fields for the selected action.")
        }
        var rule = StorageRule(folder: nil, patterns: patterns, policy: policy)
        if let value = row["id"] {
            guard let text = value as? String, let id = UUID(uuidString: text) else {
                throw invalid("needs a UUID for its id.")
            }
            rule.id = id
        }
        if let value = row["folder"] {
            guard let folder = value as? String else { throw invalid("needs an absolute path in folder.") }
            rule.folder = folder
        }
        return rule
    }

    private static func integer(_ value: Any?) -> Int? {
        // JSON booleans also bridge to NSNumber and can otherwise pass as 1.
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              let integer = number as? Int, number.stringValue == String(integer) else { return nil }
        return integer
    }

    private static func fieldCount(_ bytes: Data) -> Int {
        var quoted = false
        var escaped = false
        var count = 0
        for byte in bytes {
            if escaped { escaped = false }
            else if quoted && byte == UInt8(ascii: "\\") { escaped = true }
            else if byte == UInt8(ascii: "\"") { quoted.toggle() }
            else if !quoted && byte == UInt8(ascii: ":") { count += 1 }
        }
        return count
    }
}
