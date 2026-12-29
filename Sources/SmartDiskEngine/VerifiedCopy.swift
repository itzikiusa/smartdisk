import CryptoKit
import Darwin
import Foundation

/// Copies only the previewed regular files. The caller pins the mounted volume,
/// checks its policy, and checkpoints it after publication. The original tree
/// remains in place. No snapshot of a live database or multi-file transaction
/// across the source and destination is implied.
///
/// New directories are private. File data, ordinary mode bits, modification
/// times and download quarantine are copied. Ownership, ACLs, other attributes,
/// resource forks, sparse layout and hard-link relationships are not replicated.
public enum VerifiedCopy {
    private static func expectedTree(_ files: [InspectedFile], name: String) throws -> Layout {
        try Task.checkCancellation()
        guard valid(name), !name.hasPrefix("."),
              name == name.trimmingCharacters(in: .whitespacesAndNewlines),
              let first = files.first else { throw Failure("Choose files and a folder name.") }
        var layout = Layout()
        for file in files {
            try Task.checkCancellation()
            guard file.policy == first.policy, file.logicalBytes >= 0, file.sha256.count == SHA256.byteCount else {
                throw Failure("Choose one storage policy and repeat the preview.")
            }
            try layout.insert(file.relativePath)
        }
        layout.paths.removeAll(keepingCapacity: false)
        return layout
    }

    public static func copy(
        from source: URL, files: [InspectedFile], toDirectoryFD fd: Int32, name: String,
        progress: @Sendable (Int) -> Void = { _ in }
    ) throws {
        let layout = try expectedTree(files, name: name)
        guard StorageRules.accepts(source) else { throw changed }
        var root = stat(), volume = statfs()
        guard lstat(source.path, &root) == 0, isLocalEntry(root, S_IFDIR) else { throw changed }
        let input = try descriptor(Darwin.open(source.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW_ANY))
        defer { close(input) }
        let origin = try information(input)
        let target = try information(fd)
        guard same(root, origin), isLocalEntry(origin, S_IFDIR), isLocalEntry(target, S_IFDIR),
              fstatfs(input, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0,
              fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0 else {
            throw Failure("Choose accessible folders with local contents.")
        }
        try rejectOverlap(ancestor: origin, child: fd)
        try rejectOverlap(ancestor: target, child: input)
        var existing = stat()
        guard fstatat(fd, name, &existing, AT_SYMLINK_NOFOLLOW) != 0, errno == ENOENT else {
            throw Failure("Choose a new folder name. The destination exists or cannot be checked.")
        }

        let staging = ".smartdisk-copy-\(UUID().uuidString)"
        try Task.checkCancellation()
        try check(mkdirat(fd, staging, 0o700))
        do {
            let stage = try descriptor(openat(fd, staging, directoryFlags))
            defer { close(stage) }
            let pinned = try information(stage)
            guard pinned.st_dev == target.st_dev, isPrivateDirectory(pinned) else {
                throw Failure("The staging folder changed.")
            }
            var buffer = [UInt8](repeating: 0, count: 256 * 1024)
            var copies: [Receipt] = []
            for file in files {
                try Task.checkCancellation()
                let parts = components(file.relativePath)
                let src = try parent(input, parts, device: origin.st_dev)
                defer { close(src) }
                let dst = try parent(stage, parts, device: target.st_dev, create: true)
                defer { close(dst) }
                let receipt = try transfer(file, leaf: parts.last!, src: src, dst: dst,
                                           from: origin, to: target.st_dev, buffer: &buffer)
                copies.append(receipt)
                progress(copies.count)
            }

            // Reopen through the pinned roots, after every writer has closed.
            // Check both membership and content before the single publish.
            try layout.verify(stage, device: target.st_dev)
            for (file, receipt) in zip(files, copies) {
                try Task.checkCancellation()
                let parts = components(file.relativePath)
                let src = try parent(input, parts, device: origin.st_dev)
                defer { close(src) }
                let dst = try parent(stage, parts, device: target.st_dev)
                defer { close(dst) }
                let leaf = parts.last!
                try checkSidecars(src, leaf)
                guard unchanged(receipt.source, try entry(src, leaf)),
                      unchanged(receipt.destination, try entry(dst, leaf)) else { throw changed }
                let reader = try descriptor(openat(dst, leaf, readFlags))
                defer { close(reader) }
                let saved = try information(reader)
                guard unchanged(receipt.destination, saved),
                      saved.st_nlink == 1, saved.st_size == file.logicalBytes,
                      try quarantine(reader).map({ SHA256.hash(data: $0) }) == receipt.quarantine else { throw changed }
                try stream(file, input: reader, output: nil, buffer: &buffer)
                guard unchanged(saved, try information(reader)), unchanged(saved, try entry(dst, leaf)) else {
                    throw changed
                }
            }
            // A long byte verification can outlast a concurrent edit to an
            // earlier entry. Recheck the tree and identities before publishing.
            try layout.verify(stage, device: target.st_dev)
            for (file, receipt) in zip(files, copies) {
                try Task.checkCancellation()
                let parts = components(file.relativePath)
                let src = try parent(input, parts, device: origin.st_dev)
                defer { close(src) }
                let dst = try parent(stage, parts, device: target.st_dev)
                defer { close(dst) }
                let leaf = parts.last!
                try checkSidecars(src, leaf)
                guard unchanged(receipt.source, try entry(src, leaf)),
                      unchanged(receipt.destination, try entry(dst, leaf)) else { throw changed }
            }
            try check(fsync(stage))
            try rejectOverlap(ancestor: origin, child: fd)
            try rejectOverlap(ancestor: target, child: input)
            // The pinned descriptor still points to the old tree after a
            // rename. Confirm that the user's source path still reaches it.
            let named = try descriptor(Darwin.open(source.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW_ANY))
            defer { close(named) }
            guard same(origin, try information(named)) else { throw changed }
            try Task.checkCancellation()
            let finalStage = try entry(fd, staging)
            guard same(pinned, finalStage), isPrivateDirectory(finalStage) else { throw changed }
            try check(renameatx_np(fd, staging, fd, name, UInt32(RENAME_EXCL)))
        } catch {
            let detail = error is CancellationError ? "Copy cancelled." : error.localizedDescription
            throw Failure("\(detail) The copy was not published. Check the hidden folder \(staging) on the volume.")
        }
    }

    /// Recheck an existing published tree, including after a remount. Only the
    /// preview supplies expected file hashes. This never adopts, updates or
    /// repairs a destination. Its result covers membership and file bytes.
    public static func compare(
        files: [InspectedFile], inDirectoryFD fd: Int32, name: String,
        progress: @Sendable (Int) -> Void = { _ in }
    ) throws {
        let layout = try expectedTree(files, name: name)
        let target = try information(fd)
        var volume = statfs()
        guard isLocalEntry(target, S_IFDIR), fstatfs(fd, &volume) == 0,
              volume.f_flags & UInt32(MNT_LOCAL) != 0 else { throw changed }
        let folder = try entry(fd, name)
        guard folder.st_dev == target.st_dev, isPrivateDirectory(folder) else { throw changed }
        let pinned = try descriptor(openat(fd, name, directoryFlags))
        defer { close(pinned) }
        guard same(folder, try information(pinned)) else { throw changed }
        try layout.verify(pinned, device: folder.st_dev)

        var checked: [stat] = []
        var buffer = [UInt8](repeating: 0, count: 256 * 1024)
        for file in files {
            try Task.checkCancellation()
            let parts = components(file.relativePath)
            let directory = try parent(pinned, parts, device: folder.st_dev)
            defer { close(directory) }
            let leaf = parts.last!
            let before = try entry(directory, leaf)
            guard isLocalEntry(before, S_IFREG), before.st_dev == folder.st_dev,
                  before.st_nlink == 1, before.st_size == file.logicalBytes,
                  !file.isOriginal(before) else { throw changed }
            let reader = try descriptor(openat(directory, leaf, readFlags))
            defer { close(reader) }
            guard unchanged(before, try information(reader)) else { throw changed }
            try stream(file, input: reader, output: nil, buffer: &buffer)
            guard unchanged(before, try information(reader)) else { throw changed }
            checked.append(before)
            progress(checked.count)
        }

        // Revisit early entries after the slowest file finishes. Replacing a
        // directory must not silently turn a pinned read into a success.
        try layout.verify(pinned, device: folder.st_dev)
        for (file, before) in zip(files, checked) {
            try Task.checkCancellation()
            let parts = components(file.relativePath)
            let directory = try parent(pinned, parts, device: folder.st_dev)
            defer { close(directory) }
            guard unchanged(before, try entry(directory, parts.last!)) else { throw changed }
        }
        let final = try entry(fd, name)
        guard same(folder, final), isPrivateDirectory(final) else { throw changed }
    }

    private struct Failure: LocalizedError {
        let errorDescription: String?
        init(_ message: String) { errorDescription = message }
    }

    private static let changed = Failure("File contents or metadata changed. Repeat the preview.")
    private static let readFlags = O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK
    private static let directoryFlags = readFlags | O_DIRECTORY

    private static func check(_ result: Int32) throws {
        if result < 0 { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    }

    private static func descriptor(_ fd: Int32) throws -> Int32 {
        try check(fd)
        return fd
    }

    private static func information(_ fd: Int32) throws -> stat {
        var info = stat()
        try check(fstat(fd, &info))
        return info
    }

    private static func entry(_ fd: Int32, _ name: String) throws -> stat {
        var info = stat()
        try check(fstatat(fd, name, &info, AT_SYMLINK_NOFOLLOW))
        return info
    }

    private static func isLocalEntry(_ info: stat, _ type: mode_t) -> Bool {
        info.st_mode & S_IFMT == type && info.st_flags & UInt32(SF_DATALESS) == 0
    }

    private static func isPrivateDirectory(_ info: stat) -> Bool {
        isLocalEntry(info, S_IFDIR) && info.st_uid == geteuid() && info.st_mode & 0o777 == 0o700
    }

    private static func same(_ a: stat, _ b: stat) -> Bool {
        a.st_dev == b.st_dev && a.st_ino == b.st_ino
    }

    private static func unchanged(_ a: stat, _ b: stat) -> Bool {
        same(a, b) && isLocalEntry(b, S_IFREG) && a.st_size == b.st_size
            && a.st_mode == b.st_mode && a.st_nlink == b.st_nlink
            && a.st_mtimespec.tv_sec == b.st_mtimespec.tv_sec && a.st_mtimespec.tv_nsec == b.st_mtimespec.tv_nsec
            && a.st_ctimespec.tv_sec == b.st_ctimespec.tv_sec && a.st_ctimespec.tv_nsec == b.st_ctimespec.tv_nsec
    }

    /// Compare identities up to the filesystem root. Path prefixes alone miss
    /// mount points, case differences and aliases to the same directory.
    private static func rejectOverlap(ancestor: stat, child: Int32) throws {
        var current = try descriptor(openat(child, ".", directoryFlags))
        defer { close(current) }
        while true {
            try Task.checkCancellation()
            let here = try information(current)
            guard !same(ancestor, here) else { throw Failure("Source and destination folders overlap.") }
            let up = try descriptor(openat(current, "..", directoryFlags))
            close(current)
            current = up
            if same(here, try information(current)) { return }
        }
    }

    private static func valid(_ part: String) -> Bool {
        !part.isEmpty && part != "." && part != ".." &&
            !part.utf8.contains { $0 < 32 || $0 == 127 || $0 == 47 || $0 == 58 || $0 == 92 }
    }

    private static func components(_ path: String) -> [String] {
        // Split the POSIX separator byte, even next to a combining mark.
        path.utf8.split(separator: 47, omittingEmptySubsequences: false).map { String(decoding: $0, as: UTF8.self) }
    }

    private struct Layout {
        var children: [String: Set<String>] = ["": []]
        var paths: [String: String] = [:]

        mutating func insert(_ path: String) throws {
            let parts = VerifiedCopy.components(path)
            guard !parts.isEmpty, parts.allSatisfy(VerifiedCopy.valid) else { throw Failure("Invalid relative file path.") }
            var folder = ""
            for (index, part) in parts.enumerated() {
                let full = folder.isEmpty ? part : folder + "/" + part
                let key = full.folding(options: .caseInsensitive, locale: Locale(identifier: "en_US_POSIX"))
                let directory = index + 1 < parts.count
                if let previous = paths[key] {
                    guard previous.utf8.elementsEqual(full.utf8), directory, children[full] != nil else {
                        throw Failure("Two selected paths conflict. Choose distinct file and folder names.")
                    }
                } else {
                    paths[key] = full
                    children[folder, default: []].insert(part)
                    if directory { children[full] = [] }
                }
                folder = full
            }
        }

        func verify(_ stage: Int32, device: dev_t) throws {
            for (path, names) in children {
                try Task.checkCancellation()
                let parts = path.isEmpty ? [] : VerifiedCopy.components(path)
                let fd = try VerifiedCopy.parent(stage, parts + ["."], device: device)
                var info = stat()
                guard fstat(fd, &info) == 0, VerifiedCopy.isPrivateDirectory(info) else {
                    close(fd)
                    throw VerifiedCopy.changed
                }
                guard let dir = fdopendir(fd) else {
                    let code = errno
                    close(fd)
                    throw POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO)
                }
                defer { closedir(dir) }
                var remaining = names
                while true {
                    errno = 0
                    guard let item = readdir(dir) else {
                        guard errno == 0 && remaining.isEmpty else { throw VerifiedCopy.changed }
                        break
                    }
                    let length = Int(item.pointee.d_namlen)
                    let name = withUnsafeBytes(of: &item.pointee.d_name) {
                        String(decoding: $0.prefix(length), as: UTF8.self)
                    }
                    if name == "." || name == ".." { continue }
                    guard remaining.remove(name) != nil else { throw VerifiedCopy.changed }
                }
            }
        }
    }

    /// Each openat call sees one component. Neither source nor destination can
    /// traverse a symlink, a placeholder directory or an intervening mount.
    private static func parent(_ root: Int32, _ parts: [String], device: dev_t, create: Bool = false) throws -> Int32 {
        var current = try descriptor(openat(root, ".", directoryFlags))
        do {
            if create {
                guard isPrivateDirectory(try information(current)) else { throw changed }
            }
            for part in parts.dropLast() {
                if create && mkdirat(current, part, 0o700) != 0 && errno != EEXIST { try check(-1) }
                let before = try entry(current, part)
                guard isLocalEntry(before, S_IFDIR), before.st_dev == device,
                      !create || isPrivateDirectory(before) else { throw changed }
                let next = try descriptor(openat(current, part, directoryFlags))
                close(current)
                current = next
                guard same(before, try information(current)) else { throw changed }
            }
            return current
        } catch {
            close(current)
            throw error
        }
    }

    private struct Receipt {
        let source: stat
        let destination: stat
        let quarantine: SHA256.Digest?
    }

    private static let quarantineName = "com.apple.quarantine"

    private static func quarantine(_ fd: Int32) throws -> Data? {
        let count = fgetxattr(fd, quarantineName, nil, 0, 0, 0)
        if count < 0 && errno == ENOATTR { return nil }
        guard (0...65536).contains(count) else { throw Failure("Cannot preserve download quarantine.") }
        var data = Data(count: count)
        let bytes = data.withUnsafeMutableBytes { fgetxattr(fd, quarantineName, $0.baseAddress, count, 0, 0) }
        guard bytes == count else { throw changed }
        return data
    }

    /// Separate rules must never split a SQLite database from its live log.
    /// This is an extra guard. Other formats can still require a consistent backup.
    private static func checkSidecars(_ directory: Int32, _ leaf: String) throws {
        let sidecars = ["-wal", "-shm", "-journal"]
        let error = Failure("SQLite side files need a consistent backup. Close the database and select a standalone backup instead.")
        guard !sidecars.contains(where: leaf.lowercased().hasSuffix) else { throw error }
        var info = stat()
        // APFS can store Unicode components longer than NAME_MAX UTF-8 bytes.
        // Only the filesystem can say whether this particular name fits.
        for suffix in sidecars {
            guard fstatat(directory, leaf + suffix, &info, AT_SYMLINK_NOFOLLOW) == -1,
                  errno == ENOENT || errno == ENAMETOOLONG else {
                throw error
            }
        }
    }

    private static func transfer(_ file: InspectedFile, leaf: String, src: Int32, dst: Int32,
                                 from source: stat, to target: dev_t, buffer: inout [UInt8]) throws -> Receipt {
        try checkSidecars(src, leaf)
        let original = try entry(src, leaf)
        guard original.st_dev == source.st_dev, isLocalEntry(original, S_IFREG),
              original.st_size == file.logicalBytes, file.matchesSource(root: source, file: original) else {
            throw changed
        }
        let input = try descriptor(openat(src, leaf, readFlags))
        defer { close(input) }
        guard unchanged(original, try information(input)) else { throw changed }
        if original.st_nlink > 1 && original.st_size >= 16 {
            var header = [UInt8](repeating: 0, count: 16)
            guard pread(input, &header, 16, 0) == 16 else { throw changed }
            if header.elementsEqual("SQLite format 3\0".utf8) {
                throw Failure("Hard-linked SQLite databases can have a log under another name. Select a standalone backup.")
            }
        }
        // Validate before creating any output. A same-size replacement must
        // never leak unreviewed contents into a retained staging directory.
        try stream(file, input: input, output: nil, buffer: &buffer)
        guard unchanged(original, try information(input)), unchanged(original, try entry(src, leaf)),
              lseek(input, 0, SEEK_SET) == 0 else { throw changed }
        let mark = try quarantine(input)
        guard isPrivateDirectory(try information(dst)) else { throw changed }
        let output = try descriptor(openat(dst, leaf, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600))
        var open = true
        defer { if open { close(output) } }
        let saved = try information(output)
        guard saved.st_dev == target, saved.st_nlink == 1, isLocalEntry(saved, S_IFREG) else { throw changed }
        try stream(file, input: input, output: output, buffer: &buffer, expected: original)
        guard unchanged(original, try information(input)), unchanged(original, try entry(src, leaf)) else {
            throw changed
        }
        if let mark {
            try check(mark.withUnsafeBytes { fsetxattr(output, quarantineName, $0.baseAddress, $0.count, 0, 0) })
        }
        try check(fchmod(output, (original.st_mode & 0o777) | 0o400))
        try check(futimens(output, [original.st_atimespec, original.st_mtimespec]))
        try check(fsync(output))
        open = false
        try check(close(output))
        let completed = try entry(dst, leaf)
        guard same(saved, completed), isLocalEntry(completed, S_IFREG), completed.st_nlink == 1 else { throw changed }
        return Receipt(source: original, destination: completed, quarantine: mark.map { SHA256.hash(data: $0) })
    }

    private static func stream(_ file: InspectedFile, input: Int32, output: Int32?, buffer: inout [UInt8],
                               expected: stat? = nil) throws {
        var hasher = SHA256()
        var remaining = file.logicalBytes
        try buffer.withUnsafeMutableBytes { bytes in
            while true {
                try Task.checkCancellation()
                let n = Darwin.read(input, bytes.baseAddress, bytes.count)
                if n < 0 && errno == EINTR { continue }
                if n < 0 { try check(-1) }
                if n == 0 { break }
                guard n <= remaining else { throw changed }
                remaining -= Int64(n)
                hasher.update(bufferPointer: UnsafeRawBufferPointer(rebasing: bytes[..<n]))
                if let output {
                    guard let expected, unchanged(expected, try information(input)) else { throw changed }
                    var offset = 0
                    while offset < n {
                        let written = Darwin.write(output, bytes.baseAddress!.advanced(by: offset), n - offset)
                        if written < 0 && errno == EINTR { continue }
                        if written < 0 { try check(-1) }
                        guard written > 0 else { throw Failure("Incomplete write.") }
                        offset += written
                    }
                }
            }
        }
        guard remaining == 0, Data(hasher.finalize()) == file.sha256 else { throw changed }
    }
}
