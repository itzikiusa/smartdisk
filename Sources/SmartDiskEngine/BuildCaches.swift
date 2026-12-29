import CryptoKit
import Foundation

/// A child process opts in to specific caches. Keys that do not appear in
/// this plan retain their inherited values. In particular, never replace a
/// developer's Cargo home unless they have specifically requested it.
public struct BuildCaches: Sendable {
    public let language: String?
    private let scope: String?
    public let packageDirectory: String?

    public init(_ flags: ArraySlice<String>) throws {
        if flags.isEmpty {
            language = nil
            scope = nil
            packageDirectory = nil
            return
        }
        guard flags.count == 2, let value = flags.last else { throw Failure.options }
        if flags.first == "--rust-package-dir", value == "auto" || value.hasPrefix("/") {
            language = "rust"
            scope = nil
            packageDirectory = value
            return
        }
        packageDirectory = nil
        switch flags.first {
        case "--go-caches" where ["build", "modules", "both"].contains(value):
            language = "go"
        case "--rust-caches" where ["build", "home", "both"].contains(value):
            language = "rust"
        default:
            throw Failure.options
        }
        scope = value
    }

    /// All generated paths are relative to a pinned volume root. Output from
    /// unrelated Cargo checkouts must not compete for the same mutable files.
    public func directories(profile: String, project: String) throws -> [String: String] {
        if let language, profile != "builds" && language != profile { throw Failure.mismatch }
        // This placement has a private pair of roots validated before launch.
        if packageDirectory != nil { return [:] }
        var result: [String: String] = [:]
        switch language ?? profile {
        case "go":
            if scope != "modules" { result["GOCACHE"] = "go-build" }
            if scope != "build" { result["GOMODCACHE"] = "go/pkg/mod" }
        case "builds", "rust":
            if scope != "home" {
                let id = SHA256.hash(data: Data(project.utf8)).prefix(16).map { String(format: "%02x", $0) }.joined()
                result["CARGO_TARGET_DIR"] = "cargo/\(id)/target"
                result["CARGO_BUILD_BUILD_DIR"] = "cargo/\(id)/intermediates"
            }
            if scope == "home" || scope == "both" { result["CARGO_HOME"] = "cargo-home" }
            // Keep the original builds profile's no-flags behavior.
            if language == nil && profile == "builds" { result["GOCACHE"] = "go-build" }
        default:
            break
        }
        return result
    }

    private enum Failure: LocalizedError {
        case options, mismatch

        var errorDescription: String? {
            switch self {
            case .options: "Choose one cache option before --. Use --go-caches build|modules|both, --rust-caches build|home|both or --rust-package-dir auto|/absolute/path."
            case .mismatch: "Choose a mounted volume for that language or a general builds volume."
            }
        }
    }
}
