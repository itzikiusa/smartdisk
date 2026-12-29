import Foundation

/// A build invocation has a single cache root. Resolve a representative
/// artifact path before starting any child, sharing the preview's precedence.
public struct BuildPlacement: Sendable {
    public enum Preference {
        public static let rules = "storageRules.v1"
        public static let enabled = "enabledExtensions"
        public static let stores = "volumeFolders"
    }

    public let policy: StoragePolicy
    public let stores: [String]

    public init(artifact: URL, saved: [String: Any], language: String? = nil) throws {
        let allowed = try Self.profiles(for: language)
        let selected = (saved[Preference.enabled] as? String)?.split(separator: ",").map(String.init) ?? []
        let enabled = allowed.intersection(selected)
        guard !enabled.isEmpty else {
            throw Failure("Enable \(Self.sections(for: language)) in this SmartDisk app before using its settings.")
        }
        let rules: StorageRules
        if let raw = saved[Preference.rules] {
            guard let document = raw as? Data else { throw Failure("Review the saved storage rules in SmartDisk.") }
            rules = try StorageRules(document: document)
        } else { rules = StorageRules() }
        let paths = saved[Preference.stores] as? [String] ?? []
        guard paths.allSatisfy({ $0.hasPrefix("/") }) else { throw Failure("Review your saved volume folders.") }
        try self.init(artifact: artifact, rules: rules, stores: paths, enabled: enabled, language: language)
    }

    public init(artifact: URL, rules: StorageRules, stores: [String], language: String? = nil) throws {
        let allowed = try Self.profiles(for: language)
        // Without a language flag, an existing JSON setup keeps its generic
        // Builds default until the document opts into a specific cache.
        let named = rules.rules.compactMap { $0.policy?.extensionID }
        let enabled = language == nil ? allowed.intersection(named).union(["builds"]) : allowed
        try self.init(artifact: artifact, rules: rules, stores: stores, enabled: enabled, language: language)
    }

    private init(artifact: URL, rules: StorageRules, stores: [String],
                 enabled: Set<String>, language: String?) throws {
        guard !stores.isEmpty, stores.allSatisfy({ !$0.isEmpty && !$0.utf8.contains(0) }) else {
            throw Failure("Supply a volume from \(Self.sections(for: language)).")
        }
        let match = try rules.matcher(enabled: enabled)
        guard let choice = match(artifact), enabled.contains(choice.extensionID) else {
            throw Failure("No enabled policy in \(Self.sections(for: language)) matches this path. Review the storage rule or run your build directly.")
        }
        policy = choice
        self.stores = stores
    }

    private static func profiles(for language: String?) throws -> Set<String> {
        guard let language else { return ["builds", "go", "rust"] }
        guard language == "go" || language == "rust" else { throw Failure("Choose go or rust as the build language.") }
        return ["builds", language]
    }

    private static func sections(for language: String?) -> String {
        switch language {
        case "go": "Go caches or Dependencies and duplicated builds"
        case "rust": "Rust caches or Dependencies and duplicated builds"
        default: "Dependencies and duplicated builds, Go caches or Rust caches"
        }
    }

    private struct Failure: LocalizedError {
        let errorDescription: String?
        init(_ text: String) { errorDescription = text }
    }
}
