import Darwin
import Foundation
import SmartDiskEngine

extension VolumeStatus {
    func accepts(_ policy: StoragePolicy) -> Bool {
        accessible && verificationRequired != true && id == policy.extensionID &&
            codec == policy.codec.name && blockBytes == Int64(policy.blockBytes) &&
            sharedBlocks == policy.deduplicate && SmartDiskExtensions.all.contains { $0.id == policy.extensionID }
    }
}

/// Never fall through to a directory on the host after an eject. Hold the
/// APFS root open across publication and the helper's final checkpoint.
struct CopyClient: Sendable {
    let helper: VolumeClient

    init(helper: VolumeClient = VolumeClient()) { self.helper = helper }

    func copy(from source: URL, files: [InspectedFile], to store: URL, name: String,
              progress: @Sendable (Int) -> Void = { _ in }) async throws -> URL {
        try await perform(.publish(source), files: files, store: store, name: name, progress: progress)
    }

    func compare(files: [InspectedFile], in store: URL, name: String,
                 progress: @Sendable (Int) -> Void = { _ in }) async throws -> URL {
        try await perform(.compare, files: files, store: store, name: name, progress: progress)
    }

    private enum Action { case publish(URL), compare }

    private func perform(_ action: Action, files: [InspectedFile], store: URL, name: String,
                         progress: @Sendable (Int) -> Void) async throws -> URL {
        guard let policy = files.first?.policy, VolumeLocation.validName(name) else {
            throw VolumeError(message: "Choose files and a folder name.")
        }
        try Task.checkCancellation()
        let status = try await helper.run(.status, in: store)
        guard status.accepts(policy) else {
            throw VolumeError(message: "Match the extension, codec, block size and deduplication setting of the mounted volume.")
        }
        let fd = open(status.mountpoint, O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW_ANY)
        guard fd >= 0 else { throw Self.mountChanged }
        defer { close(fd) }
        let current = try await helper.run(.status, in: store)
        try Self.check(fd, status: current, expected: status, policy: policy)
        switch action {
        case .publish(let source):
            let input = try Self.physicalDirectory(source)
            try VerifiedCopy.copy(from: input, files: files, toDirectoryFD: fd, name: name, progress: progress)
            // A published directory must never be reported as a partial staging
            // directory, including when the user cancels during the final flush.
            do {
                let saved = try await helper.run(.checkpoint, in: store)
                try Self.check(fd, status: saved, expected: status, policy: policy)
            } catch {
                throw VolumeError(message: "The new folder “\(name)” was created, but its checkpoint is unconfirmed. Keep the originals. Eject and verify before use. \(error.localizedDescription)")
            }
        case .compare:
            do {
                try VerifiedCopy.compare(files: files, inDirectoryFD: fd, name: name, progress: progress)
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                throw VolumeError(message: "Couldn’t confirm this copy matches the preview. Keep the originals. Check the folder name and selection. \(error.localizedDescription)")
            }
            let last = try await helper.run(.status, in: store)
            try Self.check(fd, status: last, expected: status, policy: policy)
        }
        return URL(fileURLWithPath: status.mountpoint, isDirectory: true).appendingPathComponent(name, isDirectory: true)
    }

    private static let mountChanged = VolumeError(message: "The mount changed. Review the volume and try again.")

    private static func check(_ fd: Int32, status: VolumeStatus, expected: VolumeStatus, policy: StoragePolicy) throws {
        var held = stat(), named = stat(), store = stat(), volume = statfs()
        guard status.path == expected.path, status.mountpoint == expected.mountpoint,
              status.accepts(policy), fstat(fd, &held) == 0,
              lstat(status.mountpoint, &named) == 0, lstat(status.path, &store) == 0,
              held.st_dev == named.st_dev, held.st_ino == named.st_ino, held.st_dev != store.st_dev,
              fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0,
              volume.f_flags & UInt32(MNT_RDONLY) == 0 else { throw mountChanged }
        let type = withUnsafeBytes(of: &volume.f_fstypename) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
        let root = withUnsafeBytes(of: &volume.f_mntonname) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
        guard type == "apfs", root == status.mountpoint else { throw mountChanged }
    }

    static func physicalDirectory(_ folder: URL) throws -> URL {
        var info = stat(), actual = stat()
        let error = VolumeError(message: "The selected folder changed. Repeat the preview.")
        guard folder.isFileURL, !folder.path.utf8.contains(0), lstat(folder.path, &info) == 0,
              info.st_mode & S_IFMT == S_IFDIR, let path = realpath(folder.path, nil) else { throw error }
        defer { free(path) }
        guard lstat(path, &actual) == 0, actual.st_dev == info.st_dev, actual.st_ino == info.st_ino else { throw error }
        return URL(fileURLWithPath: String(cString: path), isDirectory: true)
    }
}
