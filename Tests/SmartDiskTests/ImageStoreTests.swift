import Darwin
import Foundation
import ImageStore
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class ImageStoreTests: XCTestCase {
    private func location() throws -> String {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        addTeardownBlock { try FileManager.default.removeItem(at: root) }
        guard let resolved = realpath(root.path, nil) else { throw POSIXError(.ENOENT) }
        defer { free(resolved) }
        return String(cString: resolved) + "/test.sdb"
    }

    private func checked(_ status: Int32) throws {
        if status != 0 { throw POSIXError(POSIXErrorCode(rawValue: status) ?? .EIO) }
    }

    private func withImage(_ path: String, creating config: SDImageConfig? = nil,
                           perform: (OpaquePointer) throws -> Void) throws {
        var image: OpaquePointer?
        if let config { try checked(sdi_create(path, config, &image)) }
        else { try checked(sdi_open(path, &image)) }
        let handle = try XCTUnwrap(image)
        defer { XCTAssertEqual(sdi_close(handle), 0) }
        try perform(handle)
    }

    private func read(_ image: OpaquePointer, size: Int) throws -> Data {
        var bytes = Data(repeating: 192, count: size)
        try bytes.withUnsafeMutableBytes { try checked(sdi_read(UnsafeMutableRawPointer(image), 0, $0.baseAddress, $0.count)) }
        return bytes
    }

    func testEveryRegisteredVolumePersistsItsPolicyAndEdits() throws {
        for ext in Registry.standard.extensions {
            let number = try XCTUnwrap(ext.volumeID)
            let path = try location()
            let size = ext.blockBytes
            let config = SDImageConfig(capacity: UInt64(4 * size), block_size: UInt32(size),
                                       policy: UInt32(ext.codec.rawValue), shared: ext.sharesBlocks ? 1 : 0,
                                       profile: number)
            var data = Data(repeating: 7, count: 4 * size)
            try withImage(path, creating: config) { image in
                let blank = try read(image, size: data.count)
                XCTAssertEqual(blank, Data(count: data.count))
                try data.withUnsafeBytes { try checked(sdi_write(UnsafeMutableRawPointer(image), 0, $0.baseAddress, $0.count)) }
                try checked(sdi_sync(UnsafeMutableRawPointer(image)))
                XCTAssertEqual(sdi_counters(image).commits, 1)
            }
            var saved = SDImageConfig()
            try checked(sdi_describe(path, &saved))
            XCTAssertEqual(saved.capacity, config.capacity)
            XCTAssertEqual(saved.profile, number)
            XCTAssertEqual(saved.block_size, config.block_size)
            XCTAssertEqual(saved.policy, config.policy)
            XCTAssertEqual(saved.shared, config.shared)
            try withImage(path) { image in
                XCTAssertEqual(try read(image, size: data.count), data)
                let patch = Data([3, 4, 5])
                try patch.withUnsafeBytes { try checked(sdi_write(UnsafeMutableRawPointer(image), UInt64(size - 1), $0.baseAddress, $0.count)) }
                data.replaceSubrange(size - 1 ... size + 1, with: patch)
                try checked(sdi_checkpoint(image))
                try checked(sdi_verify(image))
            }
            try withImage(path) { image in
                XCTAssertEqual(try read(image, size: data.count), data)
            }
        }
    }

    func testRefusesOverwritesAndFailedTransfersPreserveData() throws {
        let path = try location()
        let config = SDImageConfig(capacity: 8192, block_size: 4096, policy: 1, shared: 1, profile: 2)
        let input = Data((0..<8192).map { UInt8(truncatingIfNeeded: $0) })
        try withImage(path, creating: config) { image in
            try input.withUnsafeBytes { try checked(sdi_write(UnsafeMutableRawPointer(image), 0, $0.baseAddress, $0.count)) }
            var another: OpaquePointer?
            XCTAssertEqual(sdi_create(path, config, &another), EEXIST)
            XCTAssertEqual(sdi_export(image, path), EEXIST)
            XCTAssertEqual(sdi_write(UnsafeMutableRawPointer(image), 0, nil, 1), EINVAL)
            input.withUnsafeBytes { XCTAssertEqual(sdi_write(UnsafeMutableRawPointer(image), 1, $0.baseAddress, $0.count), EINVAL) }
            XCTAssertEqual(try read(image, size: input.count), input)
        }
    }

    func testEngineIdentityAndConfigBounds() throws {
        XCTAssertTrue(["rust", "blood"].contains(String(cString: sdi_engine())))
        XCTAssertEqual(String(cString: sdi_revision()).count, 64)
        let path = try location()
        for size: UInt32 in [0, 2048, 6144, 262144] {
            var image: OpaquePointer?
            let bad = SDImageConfig(capacity: 1 << 20, block_size: size, policy: 1, shared: 1, profile: 2)
            XCTAssertEqual(sdi_create(path, bad, &image), EINVAL)
            XCTAssertFalse(FileManager.default.fileExists(atPath: path))
        }
    }
}
