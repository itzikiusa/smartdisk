import Compression
import CryptoKit
import Foundation

public enum Codec: UInt8, Sendable, CaseIterable {
    case raw = 0, lz4 = 1, lzfse = 2, lzbitmap = 3

    public static let blockSize = 128 * 1024

    private var algorithm: compression_algorithm {
        switch self {
        case .raw, .lz4: COMPRESSION_LZ4
        case .lzfse: COMPRESSION_LZFSE
        case .lzbitmap: COMPRESSION_LZBITMAP
        }
    }

    public func encode(_ input: Data) -> (codec: Codec, bytes: Data) {
        guard self != .raw, input.count > SHA256.byteCount else { return (.raw, input) }
        let capacity = input.count
        var output = Data(count: capacity)
        let count = output.withUnsafeMutableBytes { dst in
            input.withUnsafeBytes { src in
                compression_encode_buffer(dst.bindMemory(to: UInt8.self).baseAddress!, capacity, src.bindMemory(to: UInt8.self).baseAddress!, input.count, nil, algorithm)
            }
        }
        guard count > 0, count + SHA256.byteCount < input.count else { return (.raw, input) }
        output.count = count
        output.append(contentsOf: SHA256.hash(data: input))
        return (self, output)
    }

    public func decode(_ input: Data, size: Int) throws -> Data {
        guard (0...Self.blockSize).contains(size) else { throw CocoaError(.fileReadCorruptFile) }
        if self == .raw {
            guard input.count == size else { throw CocoaError(.fileReadCorruptFile) }
            return input
        }
        guard input.count > SHA256.byteCount, input.count < size else {
            throw CocoaError(.fileReadCorruptFile)
        }
        var output = Data(count: size + 1)
        let count = output.withUnsafeMutableBytes { dst in
            input.withUnsafeBytes { src in
                compression_decode_buffer(dst.bindMemory(to: UInt8.self).baseAddress!, size + 1,
                                          src.bindMemory(to: UInt8.self).baseAddress!, input.count - SHA256.byteCount,
                                          nil, algorithm)
            }
        }
        guard count == size else { throw CocoaError(.fileReadCorruptFile) }
        output.count = size
        guard SHA256.hash(data: output).elementsEqual(input.suffix(SHA256.byteCount)) else {
            throw CocoaError(.fileReadCorruptFile)
        }
        return output
    }
}
