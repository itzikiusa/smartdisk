import CryptoKit
import Darwin
import Foundation
@testable import SmartDiskEngine
import SmartDiskKit
import XCTest

final class CodecComparisonTests: XCTestCase, @unchecked Sendable {
    private let policy = StoragePolicy(extensionID: "builds", codec: .lz4, blockBytes: 65536)
    private let block = 4096

    private func fixture() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        addTeardownBlock { try FileManager.default.removeItem(at: root) }
        return root
    }

    private func record(_ name: String, _ data: Data, policy custom: StoragePolicy? = nil) -> InspectedFile {
        InspectedFile(relativePath: name, policy: custom ?? policy, logicalBytes: Int64(data.count),
                      sha256: Data(SHA256.hash(data: data)))
    }

    private func put(_ name: String, _ data: Data, in folder: URL) throws -> InspectedFile {
        try data.write(to: folder.appendingPathComponent(name))
        return record(name, data)
    }

    func testCompleteSampleIncludesTailsAndHolesWithoutSharingIdenticalBlocks() throws {
        let root = try fixture()
        let chunk = Data(repeating: 82, count: block)
        let tail = Data([1, 2, 3])
        let data = chunk + chunk + Data(count: block) + tail
        let files = [try put("demo.rlib", data, in: root), try put("empty.o", Data(), in: root)]
        let comparison = try CodecComparison.compare(source: root, files: files, blockBytes: block)
        XCTAssertEqual(comparison.totalBytes, Int64(data.count))
        XCTAssertEqual(comparison.sampledBytes, comparison.totalBytes)
        XCTAssertEqual(comparison.sampledFiles, 1)
        XCTAssertEqual(comparison.sampledBlocks, 4)
        XCTAssertEqual(comparison.rows.map(\.codec), Codec.available)
        XCTAssertTrue(comparison.rows.contains { $0.codec == .raw })
        for row in comparison.rows {
            XCTAssertEqual(row.payloadBytes, Int64(2 * row.codec.encode(chunk).bytes.count + tail.count))
            XCTAssertTrue(row.encodeSeconds.isFinite && row.encodeSeconds >= 0)
            XCTAssertTrue(row.decodeSeconds.isFinite && row.decodeSeconds >= 0)
        }
        XCTAssertEqual(try Data(contentsOf: root.appendingPathComponent("demo.rlib")), data)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: root.path).sorted(), ["demo.rlib", "empty.o"])
    }

    func testSamplingWeightsByByteAndIsIndependentOfManifestOrder() throws {
        let root = try fixture()
        let zero = Data(count: block)
        let chunk = Data(repeating: 66, count: block)
        // Four strata over sixteen blocks select global blocks 2, 6, 10 and 14.
        // The middle file supplies two of the four. Only block 6 is a hole.
        let outer = zero + zero + chunk + zero
        let middle = Data(count: block * 6) + chunk + zero
        let files = [try put("a.o", outer, in: root), try put("b.o", middle, in: root),
                     try put("c.o", outer, in: root)]
        for sequence in [files, Array(files.reversed())] {
            let report = try CodecComparison.compare(source: root, files: sequence, blockBytes: block,
                                                     maxSampleBytes: block * 4 + 7)
            XCTAssertEqual(report.totalBytes, Int64(block * 16))
            XCTAssertEqual(report.sampledFiles, 3)
            XCTAssertEqual(report.sampledBlocks, 4)
            XCTAssertEqual(report.sampledBytes, Int64(block * 4))
            for row in report.rows {
                XCTAssertEqual(row.payloadBytes, Int64(3 * row.codec.encode(chunk).bytes.count))
            }
        }
    }

    func testLargeSparseFileReadsOneInteriorBlockAndAllowsAlternateBlockSizes() throws {
        let root = try fixture()
        let path = root.appendingPathComponent("sparse")
        let length: UInt64 = 64 * 1024 * 1024
        try Data().write(to: path)
        let handle = try FileHandle(forWritingTo: path)
        try handle.truncate(atOffset: length)
        try handle.seek(toOffset: length / 2)
        try handle.write(contentsOf: Data([42]))
        try handle.close()
        // A partial sample cannot require a full-file hash pass.
        let file = InspectedFile(relativePath: "sparse", policy: policy, logicalBytes: Int64(length),
                                 sha256: Data(count: SHA256.byteCount))
        for size in [4096, 8192, 16384, 32768, 65536, 131072] {
            let report = try CodecComparison.compare(source: root, files: [file], blockBytes: size,
                                                     maxSampleBytes: size)
            XCTAssertEqual(report.sampledBlocks, 1)
            XCTAssertEqual(report.sampledBytes, Int64(size))
            XCTAssertEqual(report.totalBytes, Int64(length))
            XCTAssertEqual(report.rows.first { $0.codec == .raw }?.payloadBytes, Int64(size))
        }
    }

    func testAllZeroBlocksElidePayloadAndCodecTime() throws {
        let root = try fixture()
        let file = try put("zeros.o", Data(count: block + 1), in: root)
        let report = try CodecComparison.compare(source: root, files: [file], blockBytes: block)
        XCTAssertEqual(report.sampledBlocks, 2)
        XCTAssertEqual(report.sampledBytes, Int64(block + 1))
        for row in report.rows {
            XCTAssertEqual(row.payloadBytes, 0)
            XCTAssertEqual(row.encodeSeconds, 0)
            XCTAssertEqual(row.decodeSeconds, 0)
        }
    }

    func testRefusesInvalidSelectionAndGeometry() throws {
        let root = try fixture()
        let data = Data([7])
        let file = try put("demo", data, in: root)
        let other = StoragePolicy(extensionID: "builds", codec: .raw, blockBytes: policy.blockBytes)
        let invalid = StoragePolicy(extensionID: "builds", codec: .lz4, blockBytes: 1)
        let badSize = InspectedFile(relativePath: "b", policy: policy, logicalBytes: -1, sha256: file.sha256)
        let overflow = InspectedFile(relativePath: "b", policy: policy, logicalBytes: .max, sha256: file.sha256)
        let noHash = InspectedFile(relativePath: "demo", policy: policy, logicalBytes: 1, sha256: Data())
        let selections: [[InspectedFile]] = [
            [], [record("empty", Data())], [file, file], [file, record("other", data, policy: other)],
            [record("demo", data, policy: invalid)], [badSize], [file, overflow], [noHash]
        ]
        for files in selections {
            XCTAssertThrowsError(try CodecComparison.compare(source: root, files: files, blockBytes: block))
        }
        for size in [Int.min, 0, 1024, 6144, 131073, Int.max] {
            XCTAssertThrowsError(try CodecComparison.compare(source: root, files: [file], blockBytes: size))
        }
        for limit in [-1, 0, block - 1] {
            XCTAssertThrowsError(try CodecComparison.compare(source: root, files: [file], blockBytes: block,
                                                             maxSampleBytes: limit))
        }
    }

    func testRejectsTraversalLinksAndPipes() throws {
        let root = try fixture()
        let outside = try fixture()
        let data = Data([7])
        let external = outside.appendingPathComponent("demo")
        try data.write(to: external)
        try FileManager.default.createSymbolicLink(at: root.appendingPathComponent("linked"), withDestinationURL: external)
        let alias = root.appendingPathComponent("alias")
        try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: outside)
        XCTAssertEqual(mkfifo(root.appendingPathComponent("fifo").path, 0o600), 0)
        for path in ["", ".", "..", "/absolute", "sub/../demo", "a//b", "name\0extra", "alias/demo",
                     "linked", "fifo", "../" + outside.lastPathComponent + "/demo"] {
            XCTAssertThrowsError(try CodecComparison.compare(source: root, files: [record(path, data)],
                                                             blockBytes: block), path)
        }
        XCTAssertThrowsError(try CodecComparison.compare(source: alias, files: [record("demo", data)], blockBytes: block))
    }

    func testChangedSizeOrWholeFileDigestRejectsStalePreview() throws {
        let root = try fixture()
        let file = try put("a.o", Data([9, 8, 7]), in: root)
        for replacement in [Data([1]), Data([9, 8, 6])] {
            try replacement.write(to: root.appendingPathComponent("a.o"), options: .atomic)
            XCTAssertThrowsError(try CodecComparison.compare(source: root, files: [file], blockBytes: block))
        }
    }

    func testDetectsTimestampAndParentReplacementDuringSample() throws {
        let root = try fixture()
        let dir = root.appendingPathComponent("tree")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
        let data = Data([42])
        let file = try put("tree/a.o", data, in: root)
        let path = dir.appendingPathComponent("a.o")
        try ComparisonSource.withRoot(root) { source in
            var changed = false
            XCTAssertThrowsError(try source.withFile(file) { _ in
                try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: 12345)],
                                                      ofItemAtPath: path.path)
                changed = true
            })
            XCTAssertTrue(changed)
            var replaced = false
            XCTAssertThrowsError(try source.withFile(file) { _ in
                try FileManager.default.moveItem(at: dir, to: root.appendingPathComponent("previous"))
                try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
                try data.write(to: path)
                replaced = true
            })
            XCTAssertTrue(replaced)
        }
    }

    func testCancellationBeforeSampling() async throws {
        let root = try fixture()
        let files = [try put("build.o", Data([9]), in: root)]
        let result = await Task.detached {
            withUnsafeCurrentTask { $0?.cancel() }
            return try CodecComparison.compare(source: root, files: files, blockBytes: 4096)
        }.result
        guard case .failure(let error) = result else { return XCTFail("Cancellation was ignored") }
        XCTAssertTrue(error is CancellationError)
    }
}
