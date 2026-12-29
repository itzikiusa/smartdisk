import CryptoKit
import Foundation
import SmartDiskKit

/// Experimental single-writer storage for one logical stream. Each slot contains one
/// independently replaceable record. This is separate from the read-only inspector.
struct BlockStore {
    let directory: URL
    static let magic = Data("SDB1".utf8)
    static let checksumSize = SHA256.byteCount
    static let headerSize = magic.count + 1 + 4

    init(creatingIn parent: URL) throws {
        directory = parent.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
    }

    init(reopening directory: URL) { self.directory = directory }

    func url(_ slot: UInt64) -> URL { directory.appendingPathComponent("\(slot).sdb") }

    /// Compress before any payload reaches disk. Keep a stable codec tag so the policy
    /// can change on a later write without invalidating existing records.
    func write(_ input: Data, at slot: UInt64, codec: Codec) throws {
        guard input.count <= Codec.blockSize else { throw StoreError.oversized }
        let block = codec.encode(input)
        var record = Self.magic
        record.append(block.codec.rawValue)
        withUnsafeBytes(of: UInt32(input.count).littleEndian) { record.append(contentsOf: $0) }
        record.append(block.bytes)
        let checksum = SHA256.hash(data: record)
        record.append(contentsOf: checksum)
        try record.write(to: url(slot), options: .atomic)
    }

    func read(at slot: UInt64) throws -> Data {
        let handle = try FileHandle(forReadingFrom: url(slot))
        defer { try? handle.close() }
        let overhead = Self.headerSize + Self.checksumSize
        let maxSize = overhead + Codec.blockSize
        guard let bytes = try handle.read(upToCount: maxSize + 1),
              (overhead...maxSize).contains(bytes.count), bytes.starts(with: Self.magic),
              let codec = Codec(rawValue: bytes[Self.magic.count]) else { throw StoreError.corrupt }
        let body = bytes.dropLast(Self.checksumSize)
        guard SHA256.hash(data: body).elementsEqual(bytes.suffix(Self.checksumSize)) else {
            throw StoreError.corrupt
        }
        let length = bytes.withUnsafeBytes {
            UInt32(littleEndian: $0.loadUnaligned(fromByteOffset: Self.magic.count + 1, as: UInt32.self))
        }
        return try codec.decode(Data(body.dropFirst(Self.headerSize)), size: Int(length))
    }

    enum StoreError: Error { case corrupt, oversized }
}
