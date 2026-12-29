import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class LanguageProfileTests: XCTestCase {
    private let all: Set<String> = ["databases", "go", "rust", "builds", "development"]
    private let go = URL(fileURLWithPath: "/example/go-build/example.a", isDirectory: false)
    private let rust = URL(fileURLWithPath: "/example/target/example.rlib", isDirectory: false)
    private let stores = ["/example/volume"]

    private func owner(_ path: String, _ enabled: Set<String>) -> String? {
        Registry.standard.owner(of: URL(fileURLWithPath: path, isDirectory: false), enabled: enabled)?.id
    }

    private func custom(_ id: String) -> StoragePolicy {
        StoragePolicy(extensionID: id, codec: .lz4, blockBytes: 16384)
    }

    private func saved(_ enabled: String, _ rules: StorageRules? = nil) throws -> [String: Any] {
        var result: [String: Any] = [
            BuildPlacement.Preference.enabled: enabled, BuildPlacement.Preference.stores: stores
        ]
        if let rules { result[BuildPlacement.Preference.rules] = try rules.document() }
        return result
    }

    func testStableVolumeNumbersAndDefaultPolicies() throws {
        let profiles = Registry.standard.extensions
        for (index, id) in ["development", "builds", "databases", "go", "rust"].enumerated() {
            let profile = try XCTUnwrap(profiles.first { $0.id == id })
            XCTAssertEqual(profile.volumeID, UInt32(index + 1))
            if id == "go" || id == "rust" {
                XCTAssertEqual(profile.title, id == "go" ? "Go caches" : "Rust caches")
                XCTAssertEqual(profile.codec, .lzbitmap)
                XCTAssertEqual(profile.blockBytes, 64 * 1024)
                XCTAssertTrue(profile.sharesBlocks)
            }
        }
    }

    func testSpecializedCachesAndLegacyOwnership() {
        let goFiles = ["/Users/u/Library/Caches/go-build/f0/hash-d",
                       "/workspace/go/pkg/mod/example.com/lib@v1/x.go", "/go/pkg/mod/cache/download/example.zip"]
        let rustFiles = ["/project/target/debug/deps/out.rs", "/cargo-shared-build/debug/x",
                         "/home/.cargo/registry/src/lib.rs", "/home/.cargo/git/checkouts/repo/lib.rs",
                         "/out/lib.RLIB", "/out/lib.rmeta", "/Volume/cargo-home/registry/cache/dependency.crate",
                         "/Volume/cargo-home/git/checkouts/dependency/lib.rs",
                         "/Volume/cargo/0123456789abcdef0123456789abcdef/intermediates/debug/out.rs"]
        for (language, paths) in [("go", goFiles), ("rust", rustFiles)] {
            let other = language == "go" ? "rust" : "go"
            for path in paths {
                XCTAssertEqual(owner(path, all), language, path)
                XCTAssertEqual(owner(path, [language]), language, path)
                XCTAssertEqual(owner(path, ["builds", "development", other]), "builds", path)
                XCTAssertNil(owner(path, ["development", other]), path)
                XCTAssertNil(owner(path, ["development"]), path)
            }
        }
    }

    func testActualCompilerDirectoriesClassifyUnderTheirSelectedLanguage() throws {
        for (language, flag) in [("go", "--go-caches"), ("rust", "--rust-caches")] {
            let options = try BuildCaches([flag, "both"][...])
            let folders = try options.directories(profile: language, project: "/Projects/Project A")
            for (key, directory) in folders {
                let leaf = key == "CARGO_HOME" ? "registry/cache/x.crate" : "debug/cache-file"
                let path = "/Volume/\(directory)/\(leaf)"
                XCTAssertEqual(owner(path, all), language, key)
                XCTAssertEqual(owner(path, ["builds"]), "builds", key)
            }
        }
    }

    func testPreviewSharesOnlyWithinTheSelectedCacheVolume() throws {
        let files = FileManager.default
        let root = files.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try files.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? files.removeItem(at: root) }
        let data = Data(repeating: 23, count: 65536)
        let names = ["go-build/aa/key-d", "go/pkg/mod/dependency/x.go", "target/out", "cargo-home/registry/x.rs"]
        for name in names {
            let file = root.appendingPathComponent(name)
            try files.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
            try data.write(to: file)
        }
        let preview = Inspector()
        let split = try preview.inspect(root, enabled: all, collectManifest: true)
        XCTAssertEqual(Set(split.manifest.map(\.relativePath)), Set(names))
        XCTAssertEqual(split.extensions["builds"]?.files, 0)
        for language in ["go", "rust"] {
            let totals = try XCTUnwrap(split.extensions[language])
            XCTAssertEqual(totals.files, 2)
            XCTAssertEqual(totals.repeated, Int64(data.count))
            XCTAssertGreaterThan(totals.payload, 0)
        }
        let shared = try preview.inspect(root, enabled: ["builds", "development"])
        XCTAssertEqual(shared.extensions["builds"]?.files, 4)
        XCTAssertEqual(shared.extensions["builds"]?.repeated, Int64(3 * data.count))
        XCTAssertEqual(shared.extensions["development"]?.files, 0)
    }

    func testDatabasePrecedenceGenericBuildsAndOrdinarySource() {
        for path in ["/go-build/x.log", "/target/data.sqlite", "/u/.cargo/git/db-wal", "/pkg/mod/db.jsonl"] {
            XCTAssertEqual(owner(path, all), "databases", path)
            XCTAssertNil(owner(path, all.subtracting(["databases"])), path)
        }
        for path in ["/src/main.rs", "/src/main.go", "/src/go.mod", "/retarget/out.rs", "/pkg/modules/x.go",
                     "/go-build-old/x.go", "/.cargo/registry-old/lib.rs", "/intermediates/src.rs",
                     "/cargo/1234/intermediates/src.rs", "/cargo/0123456789abcdef0123456789abcdeg/intermediates/src.rs",
                     "/other/0123456789abcdef0123456789abcdef/intermediates/src.rs"] {
            XCTAssertEqual(owner(path, all), "development", path)
            XCTAssertNil(owner(path, ["go", "rust"]), path)
        }
        for path in ["/vendor/dep.go", "/node_modules/x.json", "/out/cache.a", "/out/cache.o", "/dist/index.js"] {
            XCTAssertEqual(owner(path, all), "builds", path)
            XCTAssertNil(owner(path, ["go", "rust", "development"]), path)
        }
    }

    func testCargoCredentialsRequireExplicitRulesAndConfigurationKeepsItsOwner() {
        let explicit = StorageRules(rules: [StorageRule(folder: nil, patterns: ["*"], policy: custom("rust"))])
        for home in [".cargo", "cargo-home"] {
            for parent in ["/user", "/target", "/go-build"] {
                for leaf in ["credentials", "credentials.toml"] {
                    let path = "\(parent)/\(home)/\(leaf)"
                    XCTAssertNil(owner(path, all), path)
                    let url = URL(fileURLWithPath: path, isDirectory: false)
                    XCTAssertEqual(explicit.resolve(url, enabled: ["rust"]), custom("rust"))
                }
                for leaf in ["config", "config.toml"] {
                    XCTAssertNil(owner("\(parent)/\(home)/\(leaf)", ["go", "rust"]))
                }
            }
            XCTAssertEqual(owner("/user/\(home)/config.toml", all), "development")
            XCTAssertEqual(owner("/target/\(home)/config.toml", all), "builds")
        }
        XCTAssertEqual(owner("/src/credentials.toml", all), "development")
    }

    func testSavedSelectionRespectsEnabledSectionsAndLanguage() throws {
        for (artifact, language) in [(go, "go"), (rust, "rust")] {
            let other = language == "go" ? "rust" : "go"
            let both = try saved("builds,go,rust")
            XCTAssertEqual(try BuildPlacement(artifact: artifact, saved: both).policy.extensionID, language)
            XCTAssertEqual(try BuildPlacement(artifact: artifact, saved: saved(language), language: language)
                .policy.extensionID, language)
            XCTAssertEqual(try BuildPlacement(artifact: artifact, saved: saved("builds"), language: language)
                .policy.extensionID, "builds")
            XCTAssertEqual(try BuildPlacement(artifact: artifact, saved: both, language: other)
                .policy.extensionID, "builds")
            XCTAssertThrowsError(try BuildPlacement(artifact: artifact, saved: saved(other), language: language)) {
                XCTAssertTrue($0.localizedDescription.contains(language == "go" ? "Go caches" : "Rust caches"))
            }
            XCTAssertThrowsError(try BuildPlacement(artifact: artifact, saved: saved(other)))
        }
    }

    func testDocumentOptsInWithNamedPoliciesOrLanguageFlags() throws {
        for (artifact, language) in [(go, "go"), (rust, "rust")] {
            XCTAssertEqual(try BuildPlacement(artifact: artifact, rules: StorageRules(), stores: stores)
                .policy.extensionID, "builds")
            XCTAssertEqual(try BuildPlacement(artifact: artifact, rules: StorageRules(), stores: stores,
                                              language: language).policy.extensionID, language)
        }
        let explicit = StorageRules(rules: [StorageRule(folder: nil, patterns: ["rlib"], policy: custom("rust"))])
        let rules = try StorageRules(document: explicit.document())
        XCTAssertEqual(try BuildPlacement(artifact: rust, rules: rules, stores: stores).policy, custom("rust"))
        let another = URL(fileURLWithPath: "/target/another.rmeta", isDirectory: false)
        XCTAssertEqual(try BuildPlacement(artifact: another, rules: rules, stores: stores).policy.extensionID, "rust")
        XCTAssertEqual(try BuildPlacement(artifact: go, rules: rules, stores: stores).policy.extensionID, "builds")
        XCTAssertThrowsError(try BuildPlacement(artifact: rust, rules: rules, stores: stores, language: "go"))
        XCTAssertThrowsError(try BuildPlacement(artifact: rust, saved: saved("builds,go", rules)))
    }

    func testNativeDisabledAndConflictingRulesAreFinal() throws {
        for (artifact, language) in [(go, "go"), (rust, "rust")] {
            let other = language == "go" ? "rust" : "go"
            for choice in [nil, custom(other), custom("development")] {
                let rules = StorageRules(rules: [StorageRule(folder: nil, patterns: ["*"], policy: choice)])
                XCTAssertThrowsError(try BuildPlacement(artifact: artifact, rules: rules, stores: stores,
                                                         language: language))
                XCTAssertThrowsError(try BuildPlacement(artifact: artifact, saved: saved("builds,go,rust", rules),
                                                         language: language))
            }
            let generic = StorageRules(rules: [StorageRule(folder: nil, patterns: ["*"], policy: custom("builds"))])
            XCTAssertEqual(try BuildPlacement(artifact: artifact, rules: generic, stores: stores, language: language)
                .policy, custom("builds"))
            XCTAssertThrowsError(try BuildPlacement(artifact: artifact, saved: saved(language, generic)))
        }
        for language in ["", "Go", "java", "builds"] {
            XCTAssertThrowsError(try BuildPlacement(artifact: go, saved: saved("builds"), language: language))
            XCTAssertThrowsError(try BuildPlacement(artifact: go, rules: StorageRules(), stores: stores, language: language))
        }
    }
}
