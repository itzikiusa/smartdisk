import Foundation
import SmartDiskKit
@testable import SmartDiskEngine
import XCTest

final class BlockStoreTests: XCTestCase {
    private func makeStore() throws -> BlockStore {
        let store = try BlockStore(creatingIn: FileManager.default.temporaryDirectory)
        addTeardownBlock { try FileManager.default.removeItem(at: store.directory) }
        return store
    }

    func testReopenAndReplaceOnlyTheEditedBlock() throws {
        let store = try makeStore()
        let first = Data(repeating: 82, count: Codec.blockSize)
        var second = Data(repeating: 78, count: Codec.blockSize)
        try store.write(first, at: 0, codec: .lzfse)
        try store.write(second, at: 1, codec: .lz4)
        let before = try Data(contentsOf: store.url(0))
        XCTAssertLessThan(before.count, first.count)
        let originalInode = try store.url(0).resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier
        let reopened = BlockStore(reopening: store.directory)
        XCTAssertEqual(try reopened.read(at: 0), first)
        XCTAssertEqual(try reopened.read(at: 1), second)
        second[1024] ^= 1
        try reopened.write(second, at: 1, codec: .lzfse)
        XCTAssertEqual(try store.read(at: 1), second)
        XCTAssertLessThan(try Data(contentsOf: store.url(1)).count, second.count)
        XCTAssertEqual(try Data(contentsOf: store.url(0)), before)
        let newInode = try store.url(0).resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier
        XCTAssertTrue(try XCTUnwrap(originalInode).isEqual(newInode))
    }

    func testRejectsTruncationAndCorruption() throws {
        let store = try makeStore()
        try store.write(Data(repeating: 5, count: 8192), at: 0, codec: .lz4)
        var record = try Data(contentsOf: store.url(0))
        record[BlockStore.headerSize] ^= 1
        try record.write(to: store.url(0))
        XCTAssertThrowsError(try store.read(at: 0))
        try Data(record.prefix(4)).write(to: store.url(0))
        XCTAssertThrowsError(try store.read(at: 0))
    }

    func testRawFallbackAndFailedOverwrite() throws {
        let store = try makeStore()
        let small = Data([2])
        try store.write(small, at: 0, codec: .lz4)
        XCTAssertThrowsError(try store.write(Data(count: Codec.blockSize + 1), at: 0, codec: .lzfse))
        XCTAssertEqual(try store.read(at: 0), small)
        XCTAssertThrowsError(try store.read(at: 1))
    }
}
