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

    fileprivate mutating func addFile(_ counts: Totals) {
        files += 1
        logical += counts.logical
        payload += counts.payload
        repeated += counts.repeated
    }
}

/// The digest covers every original byte, including zeros and repeated blocks.
public struct InspectedFile: Equatable, Sendable {
    public let relativePath: String
    public let policy: StoragePolicy
    public let logicalBytes: Int64
    public let sha256: Data
    private var revision: SourceRevision?

    public init(relativePath: String, policy: StoragePolicy, logicalBytes: Int64, sha256: Data) {
        self.relativePath = relativePath
        self.policy = policy
        self.logicalBytes = logicalBytes
        self.sha256 = sha256
    }

    fileprivate init(relativePath: String, policy: StoragePolicy, sha256: Data, root: stat, file: stat) {
        self.init(relativePath: relativePath, policy: policy, logicalBytes: file.st_size, sha256: sha256)
        revision = SourceRevision(root: root, file: file)
    }

    /// A caller-supplied digest can describe arbitrary content. A live preview
    /// also binds the chosen root and file metadata, including executable bits.
    func matchesSource(root: stat, file: stat) -> Bool {
        revision == nil || revision == SourceRevision(root: root, file: file)
    }

    func isOriginal(_ file: stat) -> Bool {
        revision?.device == file.st_dev && revision?.inode == file.st_ino
    }
}

private struct SourceRevision: Equatable, Sendable {
    let device: dev_t
    let mode: mode_t
    let links: nlink_t
    let folder: ino_t
    let inode: ino_t
    let changeSeconds: time_t
    let changeNanoseconds: Int

    init(root: stat, file: stat) {
        device = file.st_dev
        mode = file.st_mode
        links = file.st_nlink
        folder = root.st_ino
        inode = file.st_ino
        changeSeconds = file.st_ctimespec.tv_sec
        changeNanoseconds = file.st_ctimespec.tv_nsec
    }
}

public struct Report: Codable, Sendable {
    public var extensions: [String: Totals]
    public fileprivate(set) var policies: [String: Totals] = [:]
    public fileprivate(set) var policyDetails: [String: StoragePolicy] = [:]
    public fileprivate(set) var manifest: [InspectedFile] = []
    public var skipped = 0
    public var linked = 0
    public var indexFull = false
    fileprivate var includePolicies = false
}

// Preserve the original CLI schema for default scans. File names and digests
// stay in memory even when a caller requests a manifest for a verified copy.
extension Report {
    private enum CodingKeys: String, CodingKey {
        case extensions, policies, policyDetails, skipped, linked, indexFull
    }

    public init(from decoder: Decoder) throws {
        let data = try decoder.container(keyedBy: CodingKeys.self)
        extensions = try data.decode([String: Totals].self, forKey: .extensions)
        skipped = try data.decode(Int.self, forKey: .skipped)
        linked = try data.decode(Int.self, forKey: .linked)
        indexFull = try data.decode(Bool.self, forKey: .indexFull)
        includePolicies = data.contains(.policies) || data.contains(.policyDetails)
        if includePolicies {
            policies = try data.decode([String: Totals].self, forKey: .policies)
            policyDetails = try data.decode([String: StoragePolicy].self, forKey: .policyDetails)
        }
    }

    public func encode(to encoder: Encoder) throws {
        var data = encoder.container(keyedBy: CodingKeys.self)
        try data.encode(extensions, forKey: .extensions)
        try data.encode(skipped, forKey: .skipped)
        try data.encode(linked, forKey: .linked)
        try data.encode(indexFull, forKey: .indexFull)
        if includePolicies {
            try data.encode(policies, forKey: .policies)
            try data.encode(policyDetails, forKey: .policyDetails)
        }
    }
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
    // Keep one scan-wide memory budget even when every folder has a different
    // policy. Only files in the same destination can share a block.
    private var hashes: [StoragePolicy: Set<SHA256.Digest>] = [:]
    private(set) var remaining = 2_000_000
    private(set) var full = false

    mutating func record(_ batch: Set<SHA256.Digest>, for policy: StoragePolicy) {
        guard !batch.isEmpty else { return }
        hashes[policy, default: []].formUnion(batch)
        remaining -= batch.count
    }

    func contains(_ hash: SHA256.Digest, for policy: StoragePolicy) -> Bool {
        hashes[policy]?.contains(hash) == true
    }

    mutating func markFull() { full = true }
}

public struct Inspector: Sendable {
    private let registry: Registry
    private let rules: StorageRules

    public init(registry: Registry = .standard, rules: StorageRules = StorageRules()) {
        self.registry = registry
        self.rules = rules
    }

    /// A broad wildcard must not select the storage engine's own live database
    /// or any incomplete staging directories left over from a previous copy.
    private func privateComponent(_ name: String) -> Bool {
        if name == ".git" || name == ".transport" || name.hasPrefix(".smartdisk-copy-") { return true }
        for prefix in [".smartdisk-export-", ".smartdisk-"] where name.hasPrefix(prefix) {
            if UUID(uuidString: String(name.dropFirst(prefix.count))) != nil { return true }
        }
        return false
    }

    private func reserved(_ folder: URL) -> Bool {
        if privateComponent(folder.lastPathComponent) { return true }
        var info = stat()
        return lstat(folder.appendingPathComponent("image.sdb").path, &info) == 0 &&
            lstat(folder.appendingPathComponent(".transport").path, &info) == 0
    }

    public func inspect(_ folder: URL, enabled: Set<String>,
                        collectManifest: Bool = false,
                        progress: @Sendable (Int) -> Void = { _ in }) throws -> Report {
        let selected = registry.extensions.filter { enabled.contains($0.id) }
        guard !selected.isEmpty else { throw InspectionError.noSelection }
        let match = try rules.matcher(enabled: enabled, registry: registry)
        var report = Report(extensions: Dictionary(uniqueKeysWithValues: selected.map { ($0.id, Totals()) }))
        report.includePolicies = !rules.rules.isEmpty
        var root = stat()
        guard StorageRules.accepts(folder), lstat(folder.path, &root) == 0, root.st_mode & S_IFMT == S_IFDIR,
              root.st_flags & UInt32(SF_DATALESS) == 0,
              FileManager.default.isReadableFile(atPath: folder.path) else { throw InspectionError.invalidFolder }
        // The directory enumerator returns physical paths, including /private
        // for /var and /tmp. Foundation's standardized URL may strip that prefix.
        guard let physical = realpath(folder.path, nil) else { throw InspectionError.invalidFolder }
        defer { free(physical) }
        let directory = URL(fileURLWithPath: String(cString: physical), isDirectory: true)
        let pin = open(physical, O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW_ANY)
        guard pin >= 0 else { throw InspectionError.invalidFolder }
        defer { close(pin) }
        var resolved = stat(), filesystem = statfs()
        guard fstatfs(pin, &filesystem) == 0, filesystem.f_flags & UInt32(MNT_LOCAL) != 0,
              fstat(pin, &resolved) == 0, resolved.st_ino == root.st_ino,
              resolved.st_dev == root.st_dev, !directory.pathComponents.contains(where: privateComponent),
              !reserved(directory) else { throw InspectionError.invalidFolder }
        let prefix = directory.path == "/" ? "/" : directory.path + "/"
        var errors = 0
        guard let entries = FileManager.default.enumerator(
            at: directory, includingPropertiesForKeys: [], options: [],
            errorHandler: { _, _ in errors += 1; return true }
        ) else { throw InspectionError.invalidFolder }

        var seen: Set<Identity> = []
        var index = BlockIndex()
        var inspected = 0
        var lastUpdate = ContinuousClock.now
        for case let file as URL in entries {
            try Task.checkCancellation()
            var info = stat()
            guard lstat(file.path, &info) == 0 else { report.skipped += 1; continue }
            if file.lastPathComponent == ".git" || info.st_dev != root.st_dev || info.st_flags & UInt32(SF_DATALESS) != 0
                || (info.st_mode & S_IFMT == S_IFDIR && reserved(file)) {
                if info.st_mode & S_IFMT == S_IFDIR { entries.skipDescendants() }
                report.skipped += 1
                continue
            }
            guard info.st_mode & S_IFMT == S_IFREG, let policy = match(file) else { continue }
            let id = Identity(device: info.st_dev, inode: info.st_ino)
            if info.st_nlink > 1 && seen.contains(id) { report.linked += 1; continue }
            guard file.path.utf8.starts(with: prefix.utf8) else { throw InspectionError.invalidFolder }
            let relative = String(decoding: file.path.utf8.dropFirst(prefix.utf8.count), as: UTF8.self)
            do {
                let (counts, digest) = try measure(relative, in: pin, info: info, policy: policy,
                                                   collectManifest: collectManifest, index: &index)
                if info.st_nlink > 1 { seen.insert(id) }
                report.extensions[policy.extensionID, default: Totals()].addFile(counts)
                let key = policy.key
                report.policies[key, default: Totals()].addFile(counts)
                // An explicit default and Automatic share one image. Preserve
                // the explicit choice regardless of enumeration order.
                if policy.deduplicateOverride != nil || report.policyDetails[key] == nil {
                    report.policyDetails[key] = policy
                }
                if let digest {
                    report.manifest.append(InspectedFile(relativePath: relative, policy: policy, sha256: digest,
                                                         root: root, file: info))
                }
                inspected += 1
                if lastUpdate.duration(to: .now) >= .milliseconds(150) {
                    progress(inspected)
                    lastUpdate = .now
                }
            } catch is CancellationError { throw CancellationError() }
            catch { report.skipped += 1 }
        }
        // A replacement at the original URL cannot inherit a scan of the old tree.
        var named = stat()
        guard lstat(folder.path, &named) == 0, named.st_dev == root.st_dev, named.st_ino == root.st_ino,
              lstat(physical, &named) == 0, named.st_dev == root.st_dev, named.st_ino == root.st_ino else {
            throw InspectionError.changed
        }
        report.skipped += errors
        report.indexFull = index.full
        return report
    }

    private func measure(_ relative: String, in root: Int32, info: stat, policy: StoragePolicy,
                         collectManifest: Bool, index: inout BlockIndex) throws -> (Totals, Data?) {
        let fd = openat(root, relative, O_RDONLY | O_NOFOLLOW_ANY | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw CocoaError(.fileReadUnknown) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        func verify(named: Bool = false) throws {
            var current = stat()
            let result = named ? fstatat(root, relative, &current, AT_SYMLINK_NOFOLLOW) : fstat(fd, &current)
            guard result == 0, current.st_dev == info.st_dev, current.st_ino == info.st_ino,
                  current.st_mode == info.st_mode, current.st_nlink == info.st_nlink,
                  current.st_flags & UInt32(SF_DATALESS) == 0,
                  current.st_ctimespec.tv_sec == info.st_ctimespec.tv_sec,
                  current.st_ctimespec.tv_nsec == info.st_ctimespec.tv_nsec,
                  current.st_size == info.st_size, current.st_mtimespec.tv_sec == info.st_mtimespec.tv_sec,
                  current.st_mtimespec.tv_nsec == info.st_mtimespec.tv_nsec else { throw InspectionError.changed }
        }
        try verify()
        var result = Totals()
        var digest = collectManifest ? SHA256() : nil
        var pending: Set<SHA256.Digest> = []
        while result.logical < info.st_size {
            try Task.checkCancellation()
            let length = min(policy.blockBytes, Int(info.st_size - result.logical))
            guard let chunk = try handle.read(upToCount: length), chunk.count == length else {
                throw InspectionError.changed
            }
            result.logical += Int64(length)
            digest?.update(data: chunk)
            if chunk.allSatisfy({ $0 == 0 }) { continue }
            if policy.deduplicate {
                let hash = SHA256.hash(data: chunk)
                if index.contains(hash, for: policy) || pending.contains(hash) {
                    result.repeated += Int64(length)
                    continue
                }
                if pending.count < index.remaining { pending.insert(hash) }
                else { index.markFull() }
            }
            result.payload += Int64(policy.codec.encode(chunk).bytes.count)
        }
        try verify()
        if collectManifest { try verify(named: true) }
        index.record(pending, for: policy)
        return (result, digest.map { Data($0.finalize()) })
    }
}
