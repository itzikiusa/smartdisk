import CryptoKit
import Darwin
import Foundation
import SmartDiskKit

public struct Totals: Codable, Sendable, Equatable {
    public var files = 0
    public var logical: Int64 = 0
    public var payload: Int64 = 0
    public var repeated: Int64 = 0
    public init() {}
}

public struct Report: Codable, Sendable {
    public var extensions: [String: Totals]
    public var skipped = 0
    public var linked = 0
    public var indexFull = false
}

public enum InspectionError: LocalizedError {
    case noSelection, invalidFolder, changed

    public var errorDescription: String? {
        switch self {
        case .noSelection: "Choose at least one available extension."
        case .invalidFolder: "Choose a readable local folder. Symbolic links cannot be used as the root."
        case .changed: "A file changed during inspection."
        }
    }
}

private struct Identity: Hashable {
    let device: dev_t
    let inode: ino_t
}

private struct BlockIndex {
    private var hashes: Set<SHA256.Digest> = []
    private let limit = 2_000_000
    private(set) var full = false

    mutating func record(_ batch: Set<SHA256.Digest>) {
        for key in batch {
            if hashes.count >= limit { full = true; break }
            hashes.insert(key)
        }
    }

    func contains(_ hash: SHA256.Digest) -> Bool { hashes.contains(hash) }
    var remaining: Int { limit - hashes.count }
    mutating func markFull() { full = true }
}

public struct Inspector: Sendable {
    private let registry: Registry
    public init(registry: Registry = .standard) { self.registry = registry }

    public func inspect(_ folder: URL, enabled: Set<String>,
                        progress: @Sendable (Int) -> Void = { _ in }) throws -> Report {
        let selected = registry.extensions.filter { enabled.contains($0.id) }
        guard !selected.isEmpty else { throw InspectionError.noSelection }
        var report = Report(extensions: Dictionary(uniqueKeysWithValues: selected.map { ($0.id, Totals()) }))
        var root = stat()
        guard folder.isFileURL, lstat(folder.path, &root) == 0, root.st_mode & S_IFMT == S_IFDIR,
              FileManager.default.isReadableFile(atPath: folder.path) else { throw InspectionError.invalidFolder }
        var errors = 0
        guard let entries = FileManager.default.enumerator(
            at: folder, includingPropertiesForKeys: [], options: [],
            errorHandler: { _, _ in errors += 1; return true }
        ) else { throw InspectionError.invalidFolder }

        var seen: Set<Identity> = []
        var indexes: [String: BlockIndex] = [:]
        var inspected = 0
        var lastUpdate = ContinuousClock.now
        for case let file as URL in entries {
            try Task.checkCancellation()
            var info = stat()
            guard lstat(file.path, &info) == 0 else { report.skipped += 1; continue }
            if file.lastPathComponent == ".git" || info.st_dev != root.st_dev || info.st_flags & UInt32(SF_DATALESS) != 0 {
                if info.st_mode & S_IFMT == S_IFDIR { entries.skipDescendants() }
                report.skipped += 1
                continue
            }
            guard info.st_mode & S_IFMT == S_IFREG, let ext = registry.owner(of: file, enabled: enabled) else { continue }
            let id = Identity(device: info.st_dev, inode: info.st_ino)
            if info.st_nlink > 1 && seen.contains(id) { report.linked += 1; continue }
            do {
                let counts = try measure(file, info: info, policy: ext, index: &indexes[ext.id, default: BlockIndex()])
                if info.st_nlink > 1 { seen.insert(id) }
                report.extensions[ext.id]!.files += 1
                report.extensions[ext.id]!.logical += counts.logical
                report.extensions[ext.id]!.payload += counts.payload
                report.extensions[ext.id]!.repeated += counts.repeated
                inspected += 1
                if lastUpdate.duration(to: .now) >= .milliseconds(150) {
                    progress(inspected)
                    lastUpdate = .now
                }
            } catch is CancellationError { throw CancellationError() }
            catch { report.skipped += 1 }
        }
        report.skipped += errors
        report.indexFull = indexes.values.contains(where: \.full)
        return report
    }

    private func measure(_ file: URL, info: stat, policy: any StorageExtension, index: inout BlockIndex) throws -> Totals {
        let fd = Darwin.open(file.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw CocoaError(.fileReadUnknown) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        func verify() throws {
            var current = stat()
            guard fstat(fd, &current) == 0, current.st_dev == info.st_dev, current.st_ino == info.st_ino,
                  current.st_size == info.st_size, current.st_mtimespec.tv_sec == info.st_mtimespec.tv_sec,
                  current.st_mtimespec.tv_nsec == info.st_mtimespec.tv_nsec else { throw InspectionError.changed }
        }
        try verify()
        var result = Totals()
        var pending: Set<SHA256.Digest> = []
        while result.logical < info.st_size {
            try Task.checkCancellation()
            let length = min(policy.blockBytes, Int(info.st_size - result.logical))
            guard let chunk = try handle.read(upToCount: length), chunk.count == length else {
                throw InspectionError.changed
            }
            result.logical += Int64(length)
            if chunk.allSatisfy({ $0 == 0 }) { continue }
            if policy.sharesBlocks {
                let hash = SHA256.hash(data: chunk)
                if index.contains(hash) || pending.contains(hash) {
                    result.repeated += Int64(length)
                    continue
                }
                if pending.count < index.remaining { pending.insert(hash) }
                else { index.markFull() }
            }
            result.payload += Int64(policy.codec.encode(chunk).bytes.count)
        }
        try verify()
        index.record(pending)
        return result
    }
}
