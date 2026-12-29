import Compression
import CryptoKit
import Foundation

public enum Codec: UInt8, Sendable, CaseIterable, Hashable, Codable {
    case raw = 0, lz4 = 1, lzfse = 2, lzbitmap = 3
    case lzmesh = 4, lzraven = 5

    public var isAvailable: Bool {
        if #available(macOS 27, *) { return true }
        return self != .lzmesh && self != .lzraven
    }

    public static var available: [Codec] { allCases.filter(\.isAvailable) }

    public var name: String { String(describing: self) }

    public var title: String {
        switch self {
        case .raw: "No compression"
        case .lz4: "LZ4"
        case .lzfse: "LZFSE"
        case .lzbitmap: "LZBitmap"
        case .lzmesh: "LZMesh"
        case .lzraven: "LZRaven"
        }
    }

    public var detail: String {
        switch self {
        case .raw: "Use for packaged media. Storage metadata still takes space."
        case .lz4: "Fast writes and reads. Usually saves less space."
        case .lzfse: "More compression work for files that change less often."
        case .lzbitmap: "A balance of speed and space for build outputs."
        case .lzmesh: "Try for smaller builds. Requires macOS 27 or later to reopen."
        case .lzraven: "Slow writes for rarely changed files. Requires macOS 27 or later to reopen."
        }
    }

    public static let blockSize = 128 * 1024

    private var algorithm: compression_algorithm {
        switch self {
        case .raw, .lz4: COMPRESSION_LZ4
        case .lzfse: COMPRESSION_LZFSE
        case .lzbitmap: COMPRESSION_LZBITMAP
        case .lzmesh: compression_algorithm(rawValue: 0xE05)
        case .lzraven: compression_algorithm(rawValue: 0xD05)
        }
    }

    public func encode(_ input: Data) -> (codec: Codec, bytes: Data) {
        guard isAvailable, self != .raw, input.count > SHA256.byteCount else { return (.raw, input) }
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
        return verifiedEncoding(output, original: input)
    }

    /// Match the block engines when estimating space. An unusable new
    /// candidate contributes the entire original block to the estimate.
    package func verifiedEncoding(_ candidate: Data, original: Data) -> (codec: Codec, bytes: Data) {
        guard let decoded = try? decode(candidate, size: original.count), decoded == original else {
            return (.raw, original)
        }
        return (self, candidate)
    }

    public func decode(_ input: Data, size: Int) throws -> Data {
        guard isAvailable else { throw CocoaError(.featureUnsupported) }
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
