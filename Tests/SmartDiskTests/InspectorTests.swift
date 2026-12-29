import CryptoKit
import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class InspectorTests: XCTestCase {
    private func fixture() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        addTeardownBlock { try FileManager.default.removeItem(at: url) }
        return url
    }

    @discardableResult
    private func put(_ data: Data, _ name: String, in root: URL) throws -> URL {
        let file = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: file)
        return file
    }

    func testWildcardSkipsBackingFoldersAndInterruptedCopies() throws {
        let root = try fixture()
        let data = Data(repeating: 1, count: 500)
        try put(data, "ordinary/file.raw", in: root)
        try put(data, "unrelated/image.sdb", in: root)
        try put(data, "Store/image.sdb", in: root)
        try put(data, "Store/image.sdb-wal", in: root)
        try put(data, "Store/.transport/file", in: root)
        try put(data, ".smartdisk-copy-temp/partial.raw", in: root)
        try put(data, ".git/objects/private/blob.rs", in: root)
        try put(data, ".smartdisk-export-\(UUID().uuidString)/image.raw", in: root)
        try put(data, ".smartdisk-\(UUID().uuidString)/seed.raw", in: root)
        try put(data, "\u{0301}file.rs", in: root)
        let policy = StoragePolicy(extensionID: "development", codec: .lz4, blockBytes: 16384)
        let inspector = Inspector(rules: StorageRules(rules: [StorageRule(folder: nil, patterns: ["*"], policy: policy)]))
        let report = try inspector.inspect(root, enabled: ["development"], collectManifest: true)
        XCTAssertEqual(Set(report.manifest.map(\.relativePath)), ["ordinary/file.raw", "unrelated/image.sdb", "\u{0301}file.rs"])
        XCTAssertThrowsError(try inspector.inspect(root.appendingPathComponent("Store"), enabled: ["development"]))
        XCTAssertThrowsError(try inspector.inspect(root.appendingPathComponent(".git/objects"), enabled: ["development"]))
    }

    func testEverySelectionIncludingAllOff() throws {
        let root = try fixture()
        let files = ["src/lib.rs", "target/debug/lib.rs", "target/debug/trace.log"]
        let ids = ["development", "builds", "databases"]
        let data = Data(repeating: 65, count: 4096)
        for file in files { try put(data, file, in: root) }
        try put(data, "unclassified.mp4", in: root)
        try put(data, ".git/config.json", in: root)
        XCTAssertThrowsError(try Inspector().inspect(root, enabled: []))
        for mask in 1...7 {
            let selected = Set(ids.indices.filter { mask & (1 << $0) != 0 }.map { ids[$0] })
            let result = try Inspector().inspect(root, enabled: selected)
            XCTAssertEqual(Set(result.extensions.keys), selected)
            for totals in result.extensions.values {
                XCTAssertEqual(totals.files, 1)
                XCTAssertEqual(totals.logical, 4096)
                XCTAssertLessThan(totals.payload, totals.logical)
                XCTAssertGreaterThan(totals.payload, 0)
            }
        }
        for file in files { XCTAssertEqual(try Data(contentsOf: root.appendingPathComponent(file)), data) }
    }

    func testDisabledOwnersStayExcluded() {
        for name in ["/go/pkg/mod/acme/x.go", "/x/node_modules/pkg/index.ts", "/x/.cargo/registry/a.rs",
                     "/x/target/debug/x.rs", "/Library/Caches/go-build/f0/a.py", "/x/app.db-wal"] {
            XCTAssertNil(Registry.standard.owner(of: URL(fileURLWithPath: name), enabled: ["development"]))
        }
        for name in ["/x/app.db-wal", "/x/a.log.3", "/x/dump.sqlite3", "/x/a.jsonl"] {
            XCTAssertEqual(Registry.standard.owner(of: URL(fileURLWithPath: name), enabled: ["databases"])?.id, "databases")
        }
    }

    func testDuplicateBlocksAcrossWorktreesAndHardLinks() throws {
        let root = try fixture()
        let policy = try XCTUnwrap(Registry.standard.extensions.first { $0.id == "builds" })
        let block = Data(repeating: 7, count: policy.blockBytes)
        let file = try put(block + block, "one/target/a", in: root)
        try put(block, "two/target/a", in: root)
        try FileManager.default.linkItem(at: file, to: root.appendingPathComponent("one/target/b"))
        let result = try Inspector().inspect(root, enabled: ["builds"])
        let totals = try XCTUnwrap(result.extensions["builds"])
        XCTAssertEqual(totals.files, 2)
        XCTAssertEqual(result.linked, 1)
        XCTAssertEqual(totals.logical, Int64(block.count * 3))
        XCTAssertEqual(totals.repeated, Int64(block.count * 2))
        XCTAssertEqual(totals.payload, Int64(policy.codec.encode(block).bytes.count))
    }

    func testIgnoresLinksAndRefusesSymlinkRoot() throws {
        let inside = try fixture()
        let outside = try fixture()
        let external = try put(Data([1]), "external.swift", in: outside)
        let dir = inside.appendingPathComponent("linked")
        try FileManager.default.createSymbolicLink(at: dir, withDestinationURL: outside)
        try FileManager.default.createSymbolicLink(at: inside.appendingPathComponent("file.swift"), withDestinationURL: external)
        let result = try Inspector().inspect(inside, enabled: ["development"])
        XCTAssertEqual(result.extensions["development"]?.files, 0)
        XCTAssertThrowsError(try Inspector().inspect(dir, enabled: ["development"]))
    }

    func testReplacingTheChosenRootDuringInspectionInvalidatesTheScan() throws {
        // Move the directory between enumeration and opening the file,
        // without depending on a race with an asynchronous scan.
        struct ReplaceRoot: StorageExtension {
            let id = "replace"
            let title = "Replace"
            let detail = "Test files"
            let symbol = "doc"
            let codec = Codec.lz4
            let source: URL
            let moved: URL
            func matches(_ path: FilePath) -> Bool {
                guard path.name == "input.rs" else { return false }
                do {
                    try FileManager.default.moveItem(at: source, to: moved)
                    try FileManager.default.createDirectory(at: source, withIntermediateDirectories: false)
                } catch { XCTFail(error.localizedDescription) }
                return true
            }
        }
        let parent = try fixture()
        let source = parent.appendingPathComponent("source", isDirectory: true)
        let moved = parent.appendingPathComponent("moved", isDirectory: true)
        try put(Data([7]), "input.rs", in: source)
        let engine = Inspector(registry: Registry([ReplaceRoot(source: source, moved: moved)]))
        XCTAssertThrowsError(try engine.inspect(source, enabled: ["replace"], collectManifest: true)) { error in
            XCTAssertEqual(error.localizedDescription, InspectionError.changed.localizedDescription)
        }
        XCTAssertEqual(try Data(contentsOf: moved.appendingPathComponent("input.rs")), Data([7]))
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: source.path), [])
    }

    func testCodecRoundTripsAndFallsBackToRaw() throws {
        for codec in Codec.allCases {
            for bytes in [Data(), Data([15]), Data(repeating: 88, count: Codec.blockSize)] {
                let packed = codec.encode(bytes)
                XCTAssertLessThanOrEqual(packed.bytes.count, bytes.count)
                XCTAssertEqual(try packed.codec.decode(packed.bytes, size: bytes.count), bytes)
                if bytes.count <= 1 { XCTAssertEqual(packed.codec, .raw) }
                if codec.isAvailable && bytes.count == Codec.blockSize {
                    XCTAssertEqual(packed.codec, codec, "An available codec unexpectedly returned raw bytes")
                }
                if !codec.isAvailable {
                    XCTAssertEqual(packed.codec, .raw)
                    XCTAssertThrowsError(try codec.decode(packed.bytes, size: bytes.count))
                }
                if packed.codec != .raw {
                    var badChecksum = packed.bytes
                    badChecksum[badChecksum.endIndex - 1] ^= 1
                    XCTAssertThrowsError(try packed.codec.decode(badChecksum, size: bytes.count))
                    XCTAssertThrowsError(try packed.codec.decode(packed.bytes, size: bytes.count - 1))
                    var changed = bytes
                    changed[changed.endIndex - 1] ^= 1
                    for (candidate, original) in [(badChecksum, bytes), (packed.bytes, changed), (Data(), bytes)] {
                        let fallback = codec.verifiedEncoding(candidate, original: original)
                        XCTAssertEqual(fallback.codec, .raw)
                        XCTAssertEqual(fallback.bytes, original)
                    }
                }
            }
        }
    }

    func testAdditionalExtensionOnlyRunsWhenSelected() throws {
        struct Extra: StorageExtension {
            let id = "extra"
            let title = "Extra"
            let detail = "Test files"
            let symbol = "doc"
            let codec = Codec.lz4
            func matches(_ path: FilePath) -> Bool { path.suffix == "other" }
        }
        let root = try fixture()
        try put(Data([0]), "x.other", in: root)
        let registry = Registry(Registry.standard.extensions + [Extra()])
        let engine = Inspector(registry: registry)
        let result = try engine.inspect(root, enabled: ["extra"])
        XCTAssertEqual(result.extensions["extra"]?.files, 1)
        XCTAssertThrowsError(try engine.inspect(root, enabled: ["bad-id"]))
        let extra = StoragePolicy(extensionID: "extra", codec: .raw, blockBytes: 4096)
        let spec = StorageRules(rules: [StorageRule(folder: nil, patterns: ["other"], policy: extra)])
        XCTAssertThrowsError(try spec.validated())
        XCTAssertEqual(try spec.validated(registry: registry), spec)
        let custom = try Inspector(registry: registry, rules: spec).inspect(root, enabled: ["extra"])
        XCTAssertEqual(custom.policies[extra.key]?.files, 1)
    }

    func testPolicyTotalsShareOnlyWithIdenticalPolicy() throws {
        let root = try fixture()
        let raw = StoragePolicy(extensionID: "builds", codec: .raw, blockBytes: 4096)
        let wide = StoragePolicy(extensionID: "builds", codec: .raw, blockBytes: 8192)
        let packed = StoragePolicy(extensionID: "builds", codec: .lz4, blockBytes: 4096)
        let rules = StorageRules(rules: [
            StorageRule(folder: nil, patterns: ["blob"], policy: raw),
            StorageRule(folder: root.appendingPathComponent("one").path, patterns: ["blob"], policy: wide),
            StorageRule(folder: nil, patterns: ["packed"], policy: packed),
            StorageRule(folder: nil, patterns: ["swift"], policy: nil),
        ])
        let chunk = Data(repeating: 3, count: 4096)
        try put(chunk + chunk, "two/a.blob", in: root)
        try put(chunk, "two/b.BLOB", in: root)
        try put(chunk, "one/c.blob", in: root)
        try put(chunk, "d.packed", in: root)
        try put(chunk, "excluded.swift", in: root)
        try put(chunk, "fallback.md", in: root)
        let result = try Inspector(rules: rules).inspect(root, enabled: ["builds", "development"])
        XCTAssertTrue(result.manifest.isEmpty)
        XCTAssertEqual(result.policies.count, 4)
        XCTAssertEqual(result.policyDetails[raw.key], raw)
        XCTAssertEqual(result.policies[raw.key]?.files, 2)
        XCTAssertEqual(result.policies[raw.key]?.repeated, 8192)
        XCTAssertEqual(result.policies[raw.key]?.payload, 4096)
        XCTAssertEqual(result.policies[wide.key]?.repeated, 0)
        XCTAssertEqual(result.policies[wide.key]?.payload, 4096)
        let encoded = Int64(Codec.lz4.encode(chunk).bytes.count)
        XCTAssertEqual(result.policies[packed.key]?.repeated, 0)
        XCTAssertEqual(result.policies[packed.key]?.payload, encoded)
        XCTAssertEqual(result.extensions["builds"]?.files, 4)
        XCTAssertEqual(result.extensions["builds"]?.logical, 4096 * 5)
        XCTAssertEqual(result.extensions["builds"]?.repeated, 8192)
        XCTAssertEqual(result.extensions["builds"]?.payload, 8192 + encoded)
        XCTAssertEqual(result.extensions["development"]?.files, 1)
        let decoded = try JSONDecoder().decode(Report.self, from: JSONEncoder().encode(result))
        XCTAssertEqual(decoded.extensions, result.extensions)
        XCTAssertEqual(decoded.policies, result.policies)
        XCTAssertEqual(decoded.policyDetails, result.policyDetails)
    }

    func testManifestHashesAllInputIncludingEmptySparseAndRepeatedBlocks() throws {
        let root = try fixture()
        let policy = StoragePolicy(extensionID: "builds", codec: .lz4, blockBytes: 4096)
        let spec = StorageRules(rules: [
            StorageRule(folder: nil, patterns: ["*"], policy: policy),
            StorageRule(folder: nil, patterns: ["skip"], policy: nil),
        ])
        let chunk = Data(repeating: 9, count: 4096)
        let bytes = chunk + Data(count: 4096) + chunk + Data([17])
        let filename = "private folder/data-π.bin"
        try put(bytes, filename, in: root)
        try put(Data(), "empty", in: root)
        try put(bytes, "native.skip", in: root)
        try put(bytes, ".git/excluded", in: root)
        let result = try Inspector(rules: spec).inspect(root, enabled: ["builds"], collectManifest: true)
        XCTAssertEqual(result.manifest.count, 2)
        XCTAssertEqual(result.extensions["builds"]?.repeated, 4096)
        for (path, content) in [(filename, bytes), ("empty", Data())] {
            let record = try XCTUnwrap(result.manifest.first { $0.relativePath == path })
            XCTAssertEqual(record.policy, policy)
            XCTAssertEqual(record.logicalBytes, Int64(content.count))
            XCTAssertEqual(record.sha256, Data(SHA256.hash(data: content)))
        }
        let json = try JSONEncoder().encode(result)
        let text = String(decoding: json, as: UTF8.self)
        XCTAssertFalse(text.contains("manifest"))
        XCTAssertFalse(text.contains("private folder"))
        XCTAssertFalse(text.contains(Data(SHA256.hash(data: bytes)).base64EncodedString()))
        XCTAssertTrue(try JSONDecoder().decode(Report.self, from: json).manifest.isEmpty)
    }

    func testDefaultJSONStaysCompatibleWhileInMemoryReportIncludesPolicies() throws {
        let root = try fixture()
        try put(Data([8]), "sample.swift", in: root)
        let result = try Inspector().inspect(root, enabled: ["development"], collectManifest: true)
        let record = try XCTUnwrap(result.manifest.first)
        XCTAssertEqual(record.relativePath, "sample.swift")
        XCTAssertEqual(result.policies[record.policy.key], result.extensions["development"])
        let data = try JSONEncoder().encode(result)
        let json = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(Set(json.keys), ["extensions", "linked", "skipped", "indexFull"])
        let legacy = try JSONDecoder().decode(Report.self, from: data)
        XCTAssertEqual(legacy.extensions, result.extensions)
        XCTAssertTrue(legacy.manifest.isEmpty)
    }

    func testInvalidRulesStopInspectionBeforeDefaultClassification() throws {
        let root = try fixture()
        try put(Data([8]), "sample.swift", in: root)
        let rules = StorageRules(rules: [StorageRule(folder: nil, patterns: ["*.*"], policy: nil)])
        XCTAssertThrowsError(try Inspector(rules: rules).inspect(root, enabled: ["development"]))
    }
}
