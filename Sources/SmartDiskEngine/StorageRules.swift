import Foundation
import SmartDiskKit

/// Files sharing a mounted image must use the same extension, codec and block size.
public struct StoragePolicy: Codable, Hashable, Sendable {
    public let extensionID: String
    public let codec: Codec
    public let blockBytes: Int

    public init(extensionID: String, codec: Codec, blockBytes: Int) {
        self.extensionID = extensionID
        self.codec = codec
        self.blockBytes = blockBytes
    }

    public var key: String { "\(extensionID)-\(codec.name)-\(blockBytes)" }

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
                guard registry.extensions.contains(where: { $0.id == policy.extensionID }) else {
                    throw invalid("uses an unknown storage extension.")
                }
                guard policy.codec.isAvailable else { throw invalid("uses a codec unavailable on this Mac.") }
                guard policy.isValid else { throw invalid("needs a valid extension and a power-of-two block size from 4 to 128 KiB.") }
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
            let policy = StoragePolicy(extensionID: owner.id, codec: owner.codec, blockBytes: owner.blockBytes)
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
