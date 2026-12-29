import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class RuleTests: XCTestCase {
    private let code = StoragePolicy(extensionID: "development", codec: .lz4, blockBytes: 4096)
    private let cache = StoragePolicy(extensionID: "builds", codec: .raw, blockBytes: 64 * 1024)
    private let log = StoragePolicy(extensionID: "databases", codec: .lzfse, blockBytes: 8192)
    private let all: Set<String> = ["development", "builds", "databases"]

    private func file(_ path: String) -> URL {
        URL(fileURLWithPath: path, isDirectory: false)
    }

    func testNormalizesBeforePersistenceAndKeepsIdentityAndOrder() throws {
        let original = StorageRules(rules: [
            StorageRule(folder: nil, patterns: [" .RS ", "*.tar.GZ", "Ts", "c++"], policy: code),
            StorageRule(folder: "/Workspace/./Local/", patterns: ["*"], policy: nil),
        ])
        let saved = try original.validated()
        XCTAssertEqual(saved.rules.map(\.id), original.rules.map(\.id))
        XCTAssertEqual(saved.rules[0].patterns, ["rs", "tar.gz", "ts", "c++"])
        XCTAssertEqual(saved.rules[1].folder, "/Workspace/Local")
        XCTAssertEqual(code.key, "development-lz4-4096")
        XCTAssertEqual(try saved.validated(), saved)
        let data = try JSONEncoder().encode(saved)
        let decoded = try JSONDecoder().decode(StorageRules.self, from: data)
        XCTAssertEqual(decoded, saved)
        XCTAssertEqual(Set([original, saved, decoded]).count, 2)
        XCTAssertNil(decoded.resolve(file("/Workspace/Local/main.rs"), enabled: all))
    }

    func testMostSpecificFolderThenLongestSuffixWithWildcardLast() throws {
        let rules = StorageRules(rules: [
            StorageRule(folder: nil, patterns: ["*"], policy: log),
            StorageRule(folder: nil, patterns: ["gz"], policy: code),
            StorageRule(folder: nil, patterns: ["*.tar.gz"], policy: cache),
            StorageRule(folder: "/Project", patterns: ["*"], policy: code),
            StorageRule(folder: "/Project", patterns: ["*.gz"], policy: log),
            StorageRule(folder: "/Project/sub", patterns: ["*"], policy: cache),
            StorageRule(folder: "/Project/sub", patterns: ["tar.gz"], policy: nil),
        ])
        let match = try rules.matcher(enabled: all)
        let cases: [(String, StoragePolicy?)] = [
            ("/Elsewhere/my.GZ", code), ("/Elsewhere/my.Tar.Gz", cache),
            ("/Elsewhere/lettersgz", log), ("/Elsewhere/extensionless", log),
            ("/Project/sub/file.gz", cache), ("/Project/sub/deeper/file.tar.gz", nil),
            ("/Project/submarine/file.tar.gz", log), ("/Project/folder/file.tar.GZ", log),
            ("/Project/a", code), ("/project/a", log), ("/Project-other/a", log),
        ]
        for (path, expected) in cases {
            XCTAssertEqual(match(file(path)), expected, path)
            XCTAssertEqual(rules.resolve(file(path), enabled: all), expected, path)
        }
    }

    func testFolderOverridesForFutureBuildDirectoriesUseStableSystemAliases() throws {
        for alias in ["tmp", "var", "etc"] {
            let path = "/\(alias)/NewWorkspace"
            let rules = StorageRules(rules: [StorageRule(folder: path, patterns: ["*"], policy: cache)])
            let match = try rules.matcher(enabled: all)
            for root in [path, "/private" + path] {
                XCTAssertEqual(match(file(root + "/target/future/executable")), cache)
            }
            let other = StorageRule(folder: "/private" + path, patterns: ["*"], policy: code)
            XCTAssertThrowsError(try StorageRules(rules: rules.rules + [other]).validated())
        }
    }

    func testExcludedAndDisabledMatchesDoNotFallThrough() throws {
        let rules = StorageRules(rules: [
            StorageRule(folder: nil, patterns: ["go", "rs"], policy: code),
            StorageRule(folder: "/src", patterns: ["rs", "swift"], policy: cache),
            StorageRule(folder: "/src", patterns: ["go", "md"], policy: nil),
        ])
        for path in ["/src/lib.rs", "/src/file.swift", "/src/nested/a.go", "/src/readme.md"] {
            XCTAssertNil(rules.resolve(file(path), enabled: ["development"]), path)
        }
        XCTAssertEqual(rules.resolve(file("/src/lib.rs"), enabled: all), cache)
        XCTAssertEqual(rules.resolve(file("/else/lib.rs"), enabled: all), code)
        XCTAssertNil(rules.resolve(file("/src/readme.md"), enabled: all))
        XCTAssertNil(rules.resolve(file("/target/a.ts"), enabled: ["development"]))
        XCTAssertNil(rules.resolve(file("/x/movie.mp4"), enabled: all))
        XCTAssertEqual(rules.resolve(file("/src/file.db"), enabled: all)?.extensionID, "databases")
        XCTAssertNil(rules.resolve(file("/src/lib.rs"), enabled: []))
    }

    func testCombiningMarkAfterSlashPreservesExcludedAncestor() throws {
        let rules = StorageRules(rules: [
            StorageRule(folder: "/project/private", patterns: ["*"], policy: nil),
            StorageRule(folder: nil, patterns: ["*"], policy: cache),
        ])
        let match = try rules.matcher(enabled: all)
        XCTAssertNil(match(file("/project/private/\u{0301}sub/file.rs")))
        XCTAssertEqual(match(file("/project/other/\u{0301}sub/file.rs")), cache)
        XCTAssertNil(match(file("/project/../\u{0301}sub/file.rs")))
    }

    func testMalformedPatternsScopesOrPoliciesRejectEntireSpecification() {
        func rejected(_ rules: [StorageRule], file: StaticString = #filePath, line: UInt = #line) {
            let spec = StorageRules(rules: rules)
            XCTAssertThrowsError(try spec.validated(), file: file, line: line)
            XCTAssertThrowsError(try spec.matcher(enabled: all), file: file, line: line)
            XCTAssertNil(spec.resolve(self.file("/src/lib.rs"), enabled: all), file: file, line: line)
        }
        for patterns in [[], [""], ["  "], ["."], ["*."], ["*.*"], ["*.a.*"], ["*txt"],
                         ["..foo"], ["tar..gz"], ["foo."], ["a/b"], ["a b"], ["a\\b"],
                         ["a?b"], ["a\0b"], [".RS", "*.rs"], ["*", "*"]] {
            rejected([StorageRule(folder: nil, patterns: patterns, policy: code)])
        }
        for folder in ["", "relative", "~/foo", "/foo/../bar", "/bad\0path"] {
            rejected([StorageRule(folder: folder, patterns: ["*"], policy: code)])
        }
        for bytes in [Int.min, -1, 0, 2048, 6144, 262144, Int.max] {
            let invalid = StoragePolicy(extensionID: "builds", codec: .lz4, blockBytes: bytes)
            rejected([StorageRule(folder: nil, patterns: ["rs"], policy: invalid)])
        }
        let unknown = StoragePolicy(extensionID: "missing", codec: .lz4, blockBytes: 4096)
        rejected([StorageRule(folder: nil, patterns: ["rs"], policy: unknown)])
        for codec in Codec.allCases where !codec.isAvailable {
            let unavailable = StoragePolicy(extensionID: "builds", codec: codec, blockBytes: 4096)
            rejected([StorageRule(folder: nil, patterns: ["rs"], policy: unavailable)])
        }
        let first = StorageRule(folder: "/src/", patterns: ["RS"], policy: nil)
        rejected([first, StorageRule(folder: "/src", patterns: ["*.rs"], policy: code)])
        rejected([first, StorageRule(id: first.id, folder: nil, patterns: ["go"], policy: cache)])
    }

    func testUnsafeURLsDoNotMatchEvenWildcardAndDefaultPolicy() throws {
        let wildcard = StorageRules(rules: [StorageRule(folder: nil, patterns: ["*"], policy: code)])
        for url in [try XCTUnwrap(URL(string: "https://example.org/file.rs")),
                    try XCTUnwrap(URL(string: "file://server/share/file.rs")),
                    URL(fileURLWithPath: "/dir/name.rs", isDirectory: true), file("/")] {
            XCTAssertNil(wildcard.resolve(url, enabled: all))
            XCTAssertNil(StorageRules().resolve(url, enabled: all))
        }
    }
}
