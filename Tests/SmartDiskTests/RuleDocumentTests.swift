import Darwin
import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class RuleDocumentTests: XCTestCase {
    private func fixture() throws -> URL {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
        addTeardownBlock { try FileManager.default.removeItem(at: folder) }
        return folder
    }

    private func document(_ entries: String) -> Data {
        Data(#"{"version":1,"rules":[\#(entries)]}"#.utf8)
    }

    func testNormalizedRoundTripPreservesOrderIdentifiersAndReadablePolicies() throws {
        let original = StorageRules(rules: [
            StorageRule(folder: "/Projects/Path: \"demo\" \\ data", patterns: ["*.Tar.Gz", ".ZIP"], policy: nil),
            StorageRule(folder: nil, patterns: ["*.o"], policy: StoragePolicy(
                extensionID: "builds", codec: .lz4, blockBytes: 16 * 1024)),
        ])
        let bytes = try original.document()
        XCTAssertEqual(try original.document(), bytes)
        XCTAssertEqual(bytes.last, 10)
        let restored = try StorageRules(document: bytes)
        XCTAssertEqual(restored, try original.validated())
        XCTAssertEqual(restored.rules.map(\.id), original.rules.map(\.id))
        XCTAssertEqual(try restored.document(), bytes)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: bytes) as? [String: Any])
        XCTAssertEqual(object["version"] as? Int, 1)
        let rows = try XCTUnwrap(object["rules"] as? [[String: Any]])
        XCTAssertEqual(rows[0]["action"] as? String, "native")
        XCTAssertEqual(rows[0]["patterns"] as? [String], ["tar.gz", "zip"])
        XCTAssertNil(rows[0]["codec"])
        XCTAssertEqual(rows[1]["action"] as? String, "volume")
        XCTAssertEqual(rows[1]["extension"] as? String, "builds")
        XCTAssertEqual(rows[1]["codec"] as? String, "lz4")
        XCTAssertEqual(rows[1]["blockKiB"] as? Int, 16)
        XCTAssertNil(rows[1]["folder"])
    }

    func testHandwrittenOptionalIDsAndAllAvailableCodecs() throws {
        for codec in Codec.available {
            let bytes = document("""
            {"patterns":["*.o"],"action":"volume","extension":"builds","codec":"\(codec.name.uppercased())","blockKiB":4},
            {"patterns":["*"],"action":"native","folder":"/Projects/private"}
            """)
            let imported = try StorageRules(document: bytes)
            XCTAssertNotEqual(imported.rules[0].id, imported.rules[1].id)
            let policy = StoragePolicy(extensionID: "builds", codec: codec, blockBytes: 4096)
            XCTAssertEqual(imported.rules[0].policy, policy)
            XCTAssertNil(imported.rules[1].policy)
            XCTAssertEqual(try StorageRules(document: imported.document()), imported)
        }
    }

    func testMalformedDocumentRejectsTheWholeImport() {
        for raw in [
            "", "null", "[]", "{}", #"{"version":2,"rules":[]}"#,
            #"{"version":true,"rules":[]}"#, #"{"version":"1","rules":[]}"#,
            #"{"version":1,"rules":[],"enabled":["builds"]}"#,
            #"{"version":1,"version":1,"rules":[]}"#, #"{"version":1,"rules":{}}"#,
        ] {
            XCTAssertThrowsError(try StorageRules(document: Data(raw.utf8)), raw)
        }
        XCTAssertThrowsError(try StorageRules(document: Data([0xff, 0xfe, 0, 0])))
        let valid = #"{"action":"native","patterns":["ignore"]}"#
        for row in [
            #"{"action":"volume","patterns":["o"]}"#,
            #"{"action":"native","patterns":["o"],"codec":null}"#,
            #"{"action":"native","patterns":["o"],"policy":{}}"#,
            #"{"action":"native","patterns":["o"],"folders":"/src"}"#,
            #"{"action":"native","patterns":["o"],"folder":null}"#,
            #"{"action":"native","patterns":["o"],"folder":"../src"}"#,
            #"{"action":"native","patterns":["o"],"id":"not-a-uuid"}"#,
            #"{"action":"native","patterns":["o"],"action":"native"}"#,
            #"{"action":"native","patterns":["o"],"\u0061ction":"native"}"#,
            #"{"action":"native","patterns":["a","*.A"]}"#,
            #"{"action":"native","patterns":[".ignore"]}"#,
            #"{"action":"archive","patterns":["o"]}"#,
            #"{"action":"native","patterns":"rs"}"#,
            #"{"action":"native","patterns":[5]}"#,
            #"{"patterns":["o"]}"#,
            #"{"action":"volume","patterns":["o"],"extension":"unknown","codec":"lz4","blockKiB":4}"#,
            #"{"action":"volume","patterns":["o"],"extension":"builds","codec":"unknown","blockKiB":4}"#,
            #"{"action":"volume","patterns":["o"],"extension":"builds","codec":"lz4","blockKiB":6}"#,
            #"{"action":"volume","patterns":["o"],"extension":"builds","codec":"lz4","blockKiB":4.5}"#,
            #"{"action":"volume","patterns":["o"],"extension":"builds","codec":"lz4","blockKiB":"4"}"#,
            #"{"action":"volume","patterns":["o"],"extension":"builds","codec":"lz4","blockKiB":9223372036854775807}"#,
        ] {
            XCTAssertThrowsError(try StorageRules(document: document(valid + "," + row)), row)
        }
    }

    func testSizeLimitCoversDiskImportInMemoryImportAndFormattedExport() throws {
        let folder = try fixture()
        let file = folder.appendingPathComponent("rules.json")
        let limit = StorageRules.maximumDocumentBytes
        var bytes = document("")
        bytes.append(Data(repeating: 32, count: limit - bytes.count))
        try bytes.write(to: file)
        XCTAssertEqual(try StorageRules.readDocument(at: file), StorageRules())
        bytes.append(32)
        try bytes.write(to: file)
        XCTAssertThrowsError(try StorageRules.readDocument(at: file))
        XCTAssertThrowsError(try StorageRules(document: bytes))
        let long = String(repeating: "x", count: limit)
        let huge = StorageRules(rules: [StorageRule(folder: nil, patterns: [long], policy: nil)])
        XCTAssertThrowsError(try huge.document())
        let invalid = StorageRules(rules: [StorageRule(folder: nil, patterns: ["?.foo"], policy: nil)])
        XCTAssertThrowsError(try invalid.document())
    }

    func testRejectsSymlinksDirectoriesMissingFilesAndPipes() throws {
        let folder = try fixture()
        let file = folder.appendingPathComponent("rules.json")
        let pipe = folder.appendingPathComponent("fifo")
        let link = folder.appendingPathComponent("alias")
        XCTAssertThrowsError(try StorageRules.readDocument(at: file))
        try document("").write(to: file)
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: file)
        XCTAssertEqual(mkfifo(pipe.path, 0o600), 0)
        for url in [folder, link, pipe, try XCTUnwrap(URL(string: "https://example.org/rules.json"))] {
            XCTAssertThrowsError(try StorageRules.readDocument(at: url), url.path)
        }
    }

    func testEditingAFileAppliesOnlyToSubsequentScans() throws {
        let root = try fixture()
        let config = root.appendingPathComponent("rules.json")
        let project = root.appendingPathComponent("project")
        try FileManager.default.createDirectory(at: project, withIntermediateDirectories: false)
        try Data([1, 2, 3]).write(to: project.appendingPathComponent("main.swift"))
        try document(#"{"action":"native","patterns":["swift"]}"#).write(to: config)
        let first = try Inspector(rules: StorageRules.readDocument(at: config))
        try document("").write(to: config, options: .atomic)
        let second = try Inspector(rules: StorageRules.readDocument(at: config))
        let original = try first.inspect(project, enabled: ["development"])
        let updated = try second.inspect(project, enabled: ["development"])
        XCTAssertEqual(original.extensions["development"]?.files, 0)
        XCTAssertEqual(updated.extensions["development"]?.files, 1)
    }
}
