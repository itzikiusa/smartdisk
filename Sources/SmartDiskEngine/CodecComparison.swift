import CryptoKit
import Darwin
import Dispatch
import Foundation
import SmartDiskKit

/// Compare the same sampled bytes on this Mac. The codec includes its checksum
/// and raw fallback. Encode time includes checking the new stream against
/// the input. Decode time models a separate read of the retained bytes.
/// File I/O, block sharing and filesystem costs are excluded.
public struct CodecComparison: Sendable {
    public let sampledBytes: Int64
    public let totalBytes: Int64
    public let sampledFiles: Int
    public let sampledBlocks: Int
    public let rows: [Row]

    public struct Row: Sendable {
        public let codec: Codec
        public private(set) var payloadBytes: Int64 = 0
        public private(set) var encodeSeconds: Double = 0
        public private(set) var decodeSeconds: Double = 0

        fileprivate init(codec: Codec) { self.codec = codec }

        fileprivate mutating func measure(_ bytes: Data) throws {
            let start = DispatchTime.now().uptimeNanoseconds
            let encoded = codec.encode(bytes)
            let middle = DispatchTime.now().uptimeNanoseconds
            let restored = try encoded.codec.decode(encoded.bytes, size: bytes.count)
            let end = DispatchTime.now().uptimeNanoseconds
            guard restored == bytes else { throw ComparisonError.inconsistent }
            payloadBytes += Int64(encoded.bytes.count)
            encodeSeconds += Double(middle - start) / 1_000_000_000
            decodeSeconds += Double(end - middle) / 1_000_000_000
        }
    }

    public static func compare(source: URL, files: [InspectedFile], blockBytes: Int,
                               maxSampleBytes: Int = 16 * 1024 * 1024) throws -> CodecComparison {
        try Task.checkCancellation()
        func supported(_ size: Int) -> Bool {
            (4096...Codec.blockSize).contains(size) && size.nonzeroBitCount == 1
        }
        guard supported(blockBytes), maxSampleBytes >= blockBytes else { throw ComparisonError.geometry }
        guard let policy = files.first?.policy, supported(policy.blockBytes), policy.codec.isAvailable,
              Registry.standard.extensions.contains(where: { $0.id == policy.extensionID }) else {
            throw ComparisonError.selection
        }

        // Sort indices, never the contents. Sampling must not depend on the
        // directory enumerator's order or on the size of the first file.
        let order = try files.indices.sorted { lhs, rhs in
            try Task.checkCancellation()
            return files[lhs].relativePath < files[rhs].relativePath
        }
        var total: Int64 = 0
        var previous: String?
        for index in order {
            try Task.checkCancellation()
            let file = files[index]
            let (sum, overflow) = total.addingReportingOverflow(file.logicalBytes)
            guard !overflow, file.logicalBytes >= 0, file.policy == policy,
                  file.sha256.count == SHA256.byteCount, file.relativePath != previous,
                  ComparisonSource.valid(file.relativePath) else { throw ComparisonError.selection }
            total = sum
            previous = file.relativePath
        }
        guard total > 0 else { throw ComparisonError.selection }

        // Take the middle byte of each equal-width stratum in the logical
        // concatenation, then align down within its file. Centers are at least
        // one block apart. A short tail consumes only its actual byte count.
        let slots = total <= Int64(maxSampleBytes) ? 0 : Int64(maxSampleBytes / blockBytes)
        func center(_ step: Int64) -> Int64 {
            guard slots != 0 else { return 0 }
            if step == slots { return total }
            // A large manifest can overflow a 64-bit intermediate product.
            let product = UInt64(total).multipliedFullWidth(by: UInt64(2 * step + 1))
            return Int64(UInt64(2 * slots).dividingFullWidth(product).quotient)
        }

        var rows = Codec.available.map { Row(codec: $0) }
        var position = center(0)
        var end: Int64 = 0
        var sampledBytes: Int64 = 0
        var sampledBlocks = 0
        var sampledFiles = 0
        let block = Int64(blockBytes)
        try ComparisonSource.withRoot(source) { root in
            for index in order {
                try Task.checkCancellation()
                let file = files[index]
                let start = end
                end += file.logicalBytes
                guard position < end else { continue }
                try root.withFile(file) { fd in
                    var contiguous: Int64 = 0
                    var hash = SHA256()
                    while position < end {
                        try Task.checkCancellation()
                        let offset = (position - start) / block * block
                        let length = min(block, file.logicalBytes - offset)
                        let bytes = try readBlock(fd, offset: offset, count: Int(length))
                        if offset == contiguous {
                            hash.update(data: bytes)
                            contiguous += length
                        }
                        if !bytes.allSatisfy({ $0 == 0 }) {
                            for i in rows.indices {
                                try Task.checkCancellation()
                                try rows[i].measure(bytes)
                            }
                        }
                        sampledBytes += length
                        sampledBlocks += 1
                        position = slots == 0 ? position + length : center(Int64(sampledBlocks))
                    }
                    // Only a fully sampled file can be compared to its preview
                    // digest. Partial samples check metadata before and after.
                    if contiguous == file.logicalBytes && !hash.finalize().elementsEqual(file.sha256) {
                        throw ComparisonError.changed
                    }
                }
                sampledFiles += 1
            }
        }
        try Task.checkCancellation()
        return CodecComparison(sampledBytes: sampledBytes, totalBytes: total, sampledFiles: sampledFiles,
                               sampledBlocks: sampledBlocks, rows: rows)
    }

    private static func readBlock(_ fd: Int32, offset: Int64, count: Int) throws -> Data {
        var bytes = Data(count: count)
        try bytes.withUnsafeMutableBytes { buffer in
            var done = 0
            while done < count {
                try Task.checkCancellation()
                let n = pread(fd, buffer.baseAddress!.advanced(by: done), count - done, offset + Int64(done))
                if n < 0 && errno == EINTR { continue }
                guard n > 0 else { throw ComparisonError.changed }
                done += n
            }
        }
        return bytes
    }
}

private enum ComparisonError: LocalizedError {
    case selection, geometry, source, changed, inconsistent

    var errorDescription: String? {
        switch self {
        case .selection: "Choose one preview group with at least one nonempty file."
        case .geometry: "Choose a power-of-two block size from 4 to 128 KiB and a sample of at least one block."
        case .source: "Choose a local preview folder with downloaded files and no symbolic links."
        case .changed: "The selected files changed or became unavailable. Repeat the preview."
        case .inconsistent: "A codec could not restore its sample exactly."
        }
    }
}

/// Keep the physical root open. Resolve each component through the preceding
/// descriptor so a replaced ancestor can never redirect a read through a link.
struct ComparisonSource {
    private let root: Int32
    private let device: dev_t

    static func valid(_ path: String) -> Bool {
        !path.isEmpty && !path.utf8.contains(0) &&
            path.utf8.split(separator: 47, omittingEmptySubsequences: false).allSatisfy {
                !$0.isEmpty && !$0.elementsEqual(".".utf8) && !$0.elementsEqual("..".utf8)
            }
    }

    private static func same(_ a: stat, _ b: stat) -> Bool {
        a.st_dev == b.st_dev && a.st_ino == b.st_ino && b.st_flags & UInt32(SF_DATALESS) == 0
    }

    private static func unchanged(_ a: stat, _ b: stat) -> Bool {
        same(a, b) && a.st_size == b.st_size && a.st_mode == b.st_mode &&
            a.st_mtimespec.tv_sec == b.st_mtimespec.tv_sec && a.st_mtimespec.tv_nsec == b.st_mtimespec.tv_nsec &&
            a.st_ctimespec.tv_sec == b.st_ctimespec.tv_sec && a.st_ctimespec.tv_nsec == b.st_ctimespec.tv_nsec
    }

    static func withRoot(_ source: URL, _ body: (ComparisonSource) throws -> Void) throws {
        var selected = stat()
        guard StorageRules.accepts(source), lstat(source.path, &selected) == 0,
              selected.st_mode & S_IFMT == S_IFDIR, selected.st_flags & UInt32(SF_DATALESS) == 0,
              let path = realpath(source.path, nil) else { throw ComparisonError.source }
        defer { free(path) }
        let fd = Darwin.open(path, O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW_ANY)
        guard fd >= 0 else { throw ComparisonError.source }
        defer { close(fd) }
        var current = stat()
        var volume = statfs()
        guard fstat(fd, &current) == 0, same(selected, current),
              fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0 else {
            throw ComparisonError.source
        }
        try body(ComparisonSource(root: fd, device: selected.st_dev))
        guard lstat(source.path, &current) == 0, same(selected, current) else { throw ComparisonError.changed }
    }

    func withFile(_ file: InspectedFile, _ body: (Int32) throws -> Void) throws {
        guard Self.valid(file.relativePath) else { throw ComparisonError.selection }
        let (fd, before) = try openFile(file)
        defer { close(fd) }
        try body(fd)
        var after = stat()
        guard fstat(fd, &after) == 0, Self.unchanged(before, after) else { throw ComparisonError.changed }
        // Resolve from the pinned root again to catch a replaced parent folder
        // even when the old file descriptor still points at unchanged bytes.
        let (again, named) = try openFile(file)
        defer { close(again) }
        guard Self.unchanged(before, named) else { throw ComparisonError.changed }
    }

    private func openFile(_ file: InspectedFile) throws -> (Int32, stat) {
        let parts = file.relativePath.utf8.split(separator: 47, omittingEmptySubsequences: false)
        var parent = root
        defer { if parent != root { close(parent) } }
        for (i, part) in parts.enumerated() {
            try Task.checkCancellation()
            let name = String(decoding: part, as: UTF8.self)
            let leaf = i == parts.count - 1
            var entry = stat()
            guard fstatat(parent, name, &entry, AT_SYMLINK_NOFOLLOW) == 0, entry.st_dev == device,
                  entry.st_flags & UInt32(SF_DATALESS) == 0, entry.st_mode & S_IFMT == (leaf ? S_IFREG : S_IFDIR),
                  !leaf || entry.st_size == file.logicalBytes else { throw ComparisonError.changed }
            let flags = O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | (leaf ? 0 : O_DIRECTORY)
            let fd = openat(parent, name, flags)
            guard fd >= 0 else { throw ComparisonError.changed }
            var opened = stat()
            guard fstat(fd, &opened) == 0, Self.same(entry, opened) else {
                close(fd)
                throw ComparisonError.changed
            }
            if leaf {
                guard Self.unchanged(entry, opened) else {
                    close(fd)
                    throw ComparisonError.changed
                }
                return (fd, opened)
            }
            if parent != root { close(parent) }
            parent = fd
        }
        throw ComparisonError.selection
    }
}
