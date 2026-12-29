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

    func testCodecRoundTripsAndFallsBackToRaw() throws {
        for codec in Codec.allCases {
            for bytes in [Data(), Data([15]), Data(repeating: 88, count: Codec.blockSize)] {
                let packed = codec.encode(bytes)
                XCTAssertLessThanOrEqual(packed.bytes.count, bytes.count)
                XCTAssertEqual(try packed.codec.decode(packed.bytes, size: bytes.count), bytes)
                if bytes.count <= 1 { XCTAssertEqual(packed.codec, .raw) }
                if packed.codec != .raw {
                    var badChecksum = packed.bytes
                    badChecksum[badChecksum.endIndex - 1] ^= 1
                    XCTAssertThrowsError(try packed.codec.decode(badChecksum, size: bytes.count))
                    XCTAssertThrowsError(try packed.codec.decode(packed.bytes, size: bytes.count - 1))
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
        let engine = Inspector(registry: Registry(Registry.standard.extensions + [Extra()]))
        let result = try engine.inspect(root, enabled: ["extra"])
        XCTAssertEqual(result.extensions["extra"]?.files, 1)
        XCTAssertThrowsError(try engine.inspect(root, enabled: ["bad-id"]))
    }
}
