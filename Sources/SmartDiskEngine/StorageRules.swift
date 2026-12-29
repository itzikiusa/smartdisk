import Foundation
import SmartDiskKit

/// A mounted image fixes the extension, codec, block size and deduplication setting.
public struct StoragePolicy: Codable, Hashable, Sendable {
    public let extensionID: String
    public let codec: Codec
    public let blockBytes: Int
    public let deduplicate: Bool

    // Keep the requested setting for document round trips and revalidation
    // against a different registry. Only the effective value identifies a volume.
    public let deduplicateOverride: Bool?
    private let defaultSharing: Bool
    private static let defaults = Dictionary(uniqueKeysWithValues:
        Registry.standard.extensions.map { ($0.id, $0.sharesBlocks) })

    public init(extensionID: String, codec: Codec, blockBytes: Int, deduplicate: Bool? = nil) {
        self.init(extensionID: extensionID, codec: codec, blockBytes: blockBytes, deduplicate: deduplicate,
                  defaultSharing: Self.defaults[extensionID] ?? false)
    }

    fileprivate init(extensionID: String, codec: Codec, blockBytes: Int, deduplicate: Bool?, defaultSharing: Bool) {
        self.extensionID = extensionID
        self.codec = codec
        self.blockBytes = blockBytes
        self.defaultSharing = defaultSharing
        self.deduplicateOverride = deduplicate
        self.deduplicate = deduplicate ?? defaultSharing
    }

    public var key: String {
        let base = "\(extensionID)-\(codec.name)-\(blockBytes)"
        guard deduplicate != defaultSharing else { return base }
        return base + (deduplicate ? "-shared" : "-separate")
    }

    public static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.extensionID == rhs.extensionID && lhs.codec == rhs.codec
            && lhs.blockBytes == rhs.blockBytes && lhs.deduplicate == rhs.deduplicate
    }

    public func hash(into hasher: inout Hasher) {
        hasher.combine(extensionID)
        hasher.combine(codec)
        hasher.combine(blockBytes)
        hasher.combine(deduplicate)
    }

    private enum CodingKeys: String, CodingKey {
        case extensionID, codec, blockBytes, deduplicate, defaultSharing
    }

    public init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        let id = try fields.decode(String.self, forKey: .extensionID)
        let requested = fields.contains(.deduplicate) ? try fields.decode(Bool.self, forKey: .deduplicate) : nil
        let fallback = fields.contains(.defaultSharing) ? try fields.decode(Bool.self, forKey: .defaultSharing)
                                                       : Self.defaults[id] ?? false
        try self.init(extensionID: id, codec: fields.decode(Codec.self, forKey: .codec),
                      blockBytes: fields.decode(Int.self, forKey: .blockBytes),
                      deduplicate: requested, defaultSharing: fallback)
    }

    public func encode(to encoder: Encoder) throws {
        var fields = encoder.container(keyedBy: CodingKeys.self)
        try fields.encode(extensionID, forKey: .extensionID)
        try fields.encode(codec, forKey: .codec)
        try fields.encode(blockBytes, forKey: .blockBytes)
        try fields.encodeIfPresent(deduplicateOverride, forKey: .deduplicate)
        // Preserve a custom registry's key and effective value in saved reports.
        if defaultSharing != (Self.defaults[extensionID] ?? false) {
            try fields.encode(defaultSharing, forKey: .defaultSharing)
        }
    }

    fileprivate var isValid: Bool {
        !extensionID.isEmpty && !extensionID.contains("/") && !extensionID.utf8.contains(0)
            && codec.isAvailable && (4096...Codec.blockSize).contains(blockBytes)
            && blockBytes.nonzeroBitCount == 1
    }
}

public struct StorageRule: Identifiable, Codable, Hashable, Sendable {
    public var id: UUID
    /// An absolute folder and all its descendants. Nil matches any location.
    public var folder: String?
    public var patterns: [String]
    /// Nil explicitly keeps a matching file on its native filesystem.
    public var policy: StoragePolicy?

    public init(id: UUID = UUID(), folder: String?, patterns: [String], policy: StoragePolicy?) {
        self.id = id
        self.folder = folder
        self.patterns = patterns
        self.policy = policy
    }

    // Rule editing must distinguish an explicit choice from Automatic even
    // when the two currently select the same physical volume.
    public static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.id == rhs.id && lhs.folder == rhs.folder && lhs.patterns == rhs.patterns
            && lhs.policy == rhs.policy && lhs.policy?.deduplicateOverride == rhs.policy?.deduplicateOverride
    }

    public func hash(into hasher: inout Hasher) {
        hasher.combine(id)
        hasher.combine(folder)
        hasher.combine(patterns)
        hasher.combine(policy)
        hasher.combine(policy?.deduplicateOverride)
    }
}

private struct RuleError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

public struct StorageRules: Codable, Hashable, Sendable {
    public var rules: [StorageRule]

    public init(rules: [StorageRule] = []) {
        self.rules = rules
    }

    public func validated() throws -> StorageRules {
        try validated(registry: .standard)
    }

    public func validated(registry: Registry) throws -> StorageRules {
        var ids: Set<UUID> = []
        var used: [String: Set<String>] = [:]
        var result = self
        for (index, rule) in rules.enumerated() {
            func invalid(_ reason: String) -> RuleError {
                RuleError(message: "Rule \(index + 1) \(reason)")
            }
            guard ids.insert(rule.id).inserted else { throw invalid("has a duplicate identifier.") }
            if let policy = rule.policy {
                guard let profile = registry.extensions.first(where: { $0.id == policy.extensionID }) else {
                    throw invalid("uses an unknown storage extension.")
                }
                guard policy.codec.isAvailable else { throw invalid("uses a codec unavailable on this Mac.") }
                guard policy.isValid else { throw invalid("needs a valid extension and a power-of-two block size from 4 to 128 KiB.") }
                result.rules[index].policy = StoragePolicy(extensionID: profile.id, codec: policy.codec,
                                                           blockBytes: policy.blockBytes,
                                                           deduplicate: policy.deduplicateOverride,
                                                           defaultSharing: profile.sharesBlocks)
            }
            var scope = ""
            if let folder = rule.folder {
                guard Self.accepts(path: folder) else {
                    throw invalid("needs an absolute folder without parent traversal.")
                }
                scope = Self.scope(folder)
                result.rules[index].folder = scope
            }
            guard !rule.patterns.isEmpty else { throw invalid("needs at least one file suffix or *.") }
            var patterns: [String] = []
            for raw in rule.patterns {
                guard let pattern = Self.normalized(raw) else {
                    throw invalid("has an invalid suffix. Use rs, .rs, *.tar.gz or *.")
                }
                guard used[scope, default: []].insert(pattern).inserted else {
                    throw invalid("repeats “\(pattern)” in the same folder scope.")
                }
                patterns.append(pattern)
            }
            result.rules[index].patterns = patterns
        }
        return result
    }

    private static func normalized(_ raw: String) -> String? {
        var pattern = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if pattern == "*" { return pattern }
        if pattern.hasPrefix("*.") { pattern.removeFirst(2) }
        else if pattern.hasPrefix(".") { pattern.removeFirst() }
        let parts = pattern.split(separator: ".", omittingEmptySubsequences: false)
        guard !pattern.isEmpty, parts.allSatisfy({ part in
            !part.isEmpty && part.allSatisfy { $0.isLetter || $0.isNumber || "_-+".contains($0) }
        }) else { return nil }
        return pattern
    }

    private static func accepts(path: String) -> Bool {
        path.utf8.first == 47 && !path.utf8.contains(0) &&
            !path.utf8.split(separator: 47).contains { $0.elementsEqual("..".utf8) }
    }

    /// Foundation may shorten /private/var to /var only for existing directories.
    /// Keep the same spelling for the preview and a not-yet-created Cargo path.
    fileprivate static func scope(_ path: String) -> String {
        let components = path.utf8.split(separator: 47).map { String(decoding: $0, as: UTF8.self) }.filter { $0 != "." }
        let prefix: String
        switch components.first {
        case "tmp", "var", "etc": prefix = "/private/"
        default: prefix = "/"
        }
        return prefix + components.joined(separator: "/")
    }

    static func accepts(_ url: URL) -> Bool {
        url.isFileURL && (url.host?.isEmpty != false || url.host == "localhost")
            && url.query == nil && url.fragment == nil && accepts(path: url.path)
    }

    /// Validate once and reuse the same immutable lookup for every file in a scan.
    public func matcher(enabled: Set<String>, registry: Registry = .standard) throws
        -> @Sendable (URL) -> StoragePolicy? {
        let table = RuleTable(try validated(registry: registry))
        return { file in
            guard Self.accepts(file), !file.hasDirectoryPath, file.path != "/" else { return nil }
            if let rule = table.match(file) {
                // A matching exclusion or a disabled owner is final.
                guard let policy = rule.policy, enabled.contains(policy.extensionID) else { return nil }
                return policy
            }
            guard let owner = registry.owner(of: file, enabled: enabled) else { return nil }
            let policy = StoragePolicy(extensionID: owner.id, codec: owner.codec, blockBytes: owner.blockBytes,
                                       deduplicate: nil, defaultSharing: owner.sharesBlocks)
            return policy.isValid ? policy : nil
        }
    }

    /// An invalid specification must never silently re-enable a native-only file.
    public func resolve(_ url: URL, enabled: Set<String>, registry: Registry = .standard) -> StoragePolicy? {
        guard let match = try? matcher(enabled: enabled, registry: registry) else { return nil }
        return match(url)
    }
}

private struct RuleTable: Sendable {
    // Empty scope is global. The explicit root scope "/" takes precedence.
    private var scopes: [String: [String: StorageRule]] = [:]

    init(_ validated: StorageRules) {
        for rule in validated.rules {
            for pattern in rule.patterns {
                scopes[rule.folder ?? "", default: [:]][pattern] = rule
            }
        }
    }

    func match(_ file: URL) -> StorageRule? {
        guard !scopes.isEmpty else { return nil }
        let name = file.lastPathComponent.lowercased()
        func within(_ scope: String) -> StorageRule? {
            guard let matches = scopes[scope] else { return nil }
            // Walking dots from the left tries tar.gz before gz. A given
            // scope and suffix occur at most once in a valid rule list.
            for dot in name.indices where name[dot] == "." {
                if let rule = matches[String(name[name.index(after: dot)...])] { return rule }
            }
            return matches["*"]
        }
        if scopes.count > 1 || scopes[""] == nil {
            var folder = StorageRules.scope(file.deletingLastPathComponent().path)
            while !folder.isEmpty {
                if let rule = within(folder) { return rule }
                // A combining mark can join a slash in Swift's grapheme model.
                // Walk POSIX separator bytes to keep every excluded ancestor.
                guard folder != "/", let slash = folder.utf8.lastIndex(of: 47) else { break }
                folder = slash == folder.startIndex ? "/" : String(decoding: folder.utf8[..<slash], as: UTF8.self)
            }
        }
        return within("")
    }
}
