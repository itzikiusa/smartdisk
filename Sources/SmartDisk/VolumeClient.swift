import Darwin
import Foundation
import SmartDiskKit

struct VolumeStatus: Decodable, Sendable {
    private struct Metrics: Decodable, Sendable {
        let errors: UInt64?
        let encoding_fallbacks: UInt64?
    }

    let engine: String?
    let path: String
    let id: String
    let mounted: Bool
    let mountpoint: String
    let capacityBytes: Int64
    let physicalBytes: Int64
    let usedBytes: Int64?
    let hostAvailableBytes: Int64?
    let blockBytes: Int64?
    let codec: String?
    let sharedBlocks: Bool?
    let sharing: BlockSharing?
    let cleanupPending: Bool?
    let verificationRequired: Bool?
    let recoveryNotice: String?
    private let reportedError: String?
    private let metrics: Metrics?

    var storageError: String? {
        if let reportedError { return reportedError }
        // Preserve a storage warning from a helper that reported the counter
        // without a matching error description.
        guard (metrics?.errors ?? 0) > 0 else { return nil }
        return "A storage request failed. Stop writing, eject and verify. Check recent writes against a backup."
    }

    var originalBlockWrites: UInt64? {
        guard accessible, metrics?.errors == 0, let n = metrics?.encoding_fallbacks, n > 0 else {
            return nil
        }
        return n
    }

    var needsEject: Bool { mounted || cleanupPending == true }
    var accessible: Bool { mounted && cleanupPending != true && storageError == nil }
    var canExport: Bool { !needsEject && storageError == nil }
    var canMount: Bool { canExport && verificationRequired != true }
    var codecTitle: String? {
        guard let codec else { return nil }
        return Codec.allCases.first { $0.name == codec }?.title ?? codec.uppercased()
    }

    func engineLabel(bundleID: String?) -> String? {
        guard let engine, !engine.isEmpty else { return nil }
        guard needsEject else { return "\(engine.capitalized) engine" }
        let owner = "Managed by SmartDisk \(engine.capitalized)"
        guard let app = bundleID?.components(separatedBy: ".").last,
              ["blood", "rust"].contains(app), app != engine.lowercased() else { return owner }
        return "\(owner) · This app uses \(app.capitalized)"
    }

    private enum CodingKeys: String, CodingKey {
        case engine, path, id, mounted, mountpoint
        case capacityBytes = "capacity_bytes"
        case physicalBytes = "physical_bytes"
        case usedBytes = "used_bytes"
        case hostAvailableBytes = "host_available_bytes"
        case blockBytes = "block_bytes"
        case codec
        case sharedBlocks = "shared_blocks"
        case sharing
        case cleanupPending = "cleanup_pending"
        case verificationRequired = "verification_required"
        case recoveryNotice = "recovery_notice"
        case reportedError = "storage_error"
        case metrics
    }
}

enum VolumeAction: Sendable {
    case create(extensionID: String, gib: Int, codec: Codec? = nil, blockKiB: Int? = nil, deduplicate: Bool? = nil)
    case status
    case checkpoint
    case mount
    case eject
    case verify
    case export(URL)

    func arguments(path: String) -> [String] {
        switch self {
        case let .create(id, size, codec, blockKiB, deduplicate):
            var args = ["create", path, id, String(size)]
            if let codec { args += ["--codec", codec.name] }
            if let blockKiB { args += ["--block-kib", String(blockKiB)] }
            if let deduplicate { args += ["--dedup", deduplicate ? "on" : "off"] }
            return args
        case .status: return ["status", path]
        case .checkpoint: return ["checkpoint", path]
        case .mount: return ["mount", path]
        case .eject: return ["eject", path]
        case .verify: return ["verify", path]
        case let .export(destination): return ["export", path, destination.path]
        }
    }
}

struct VolumeError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

/// Invokes the same local helper as the terminal. No shell or persistent UI-owned daemon.
struct VolumeClient: Sendable {
    let executable: URL?

    init(executable: URL? = Bundle.main.executableURL?
        .deletingLastPathComponent().appendingPathComponent("smartdisk-volume")) {
        self.executable = executable
    }

    func run(_ action: VolumeAction, in store: URL) async throws -> VolumeStatus {
        try await withCheckedThrowingContinuation { continuation in
            // Neither a child process nor a slow backing volume should block the UI actor.
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(with: Result { try invoke(action, in: store) })
            }
        }
    }

    private func invoke(_ action: VolumeAction, in store: URL) throws -> VolumeStatus {
        let manager = FileManager.default
        guard let executable, manager.isExecutableFile(atPath: executable.path) else {
            throw VolumeError(message: "The smartdisk-volume helper is missing. Open the app built by scripts/build-app.sh.")
        }
        guard store.isFileURL, store.path != "/" else {
            throw VolumeError(message: "Choose a local SmartDisk folder.")
        }
        if case let .create(_, _, codec, blockKiB, _) = action {
            if let codec, !codec.isAvailable {
                throw VolumeError(message: "\(codec.title) is unavailable on this Mac. Choose another codec.")
            }
            if let blockKiB, !VolumeCreation.blockSizesKiB.contains(blockKiB) {
                throw VolumeError(message: "Choose a supported block size.")
            }
            let parent = store.deletingLastPathComponent()
            // Never recreate a user-selected path if the disk has since been disconnected.
            if parent.standardizedFileURL.path == VolumeLocation.home.standardizedFileURL.path {
                try manager.createDirectory(at: parent, withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
            }
            var existing = stat()
            guard lstat(store.path, &existing) == -1, errno == ENOENT else {
                throw VolumeError(message: "That name is already in use. Choose another name or open the existing volume.")
            }
        }
        let location = if case .create = action { store.deletingLastPathComponent() } else { store }
        guard try location.resourceValues(forKeys: [.volumeIsLocalKey]).volumeIsLocal == true else {
            throw VolumeError(message: "Choose a folder on a local disk.")
        }
        if case let .export(destination) = action {
            try Self.validateExport(destination, outside: store)
        }

        let process = Process()
        process.executableURL = executable
        process.arguments = action.arguments(path: store.path)
        process.standardInput = FileHandle.nullDevice
        let (data, diagnostics) = try Self.capture(process)
        guard process.terminationStatus == 0, process.terminationReason == .exit else {
            let detail = String(decoding: diagnostics, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            throw VolumeError(message: detail.isEmpty ? "The volume helper stopped. Refresh the volume and try again." : detail)
        }
        guard data.count <= Self.responseLimit else {
            throw VolumeError(message: "The volume helper returned too much data. Refresh its status.")
        }
        guard let status = try? JSONDecoder().decode(VolumeStatus.self, from: data),
              status.path.hasPrefix("/"), status.mountpoint.hasPrefix("/"),
              !status.id.isEmpty, status.capacityBytes > 0, status.physicalBytes >= 0, (status.usedBytes ?? 0) >= 0,
              URL(fileURLWithPath: status.path).resolvingSymlinksInPath().path == store.resolvingSymlinksInPath().path,
              URL(fileURLWithPath: status.mountpoint).standardizedFileURL.path ==
                URL(fileURLWithPath: status.path).appendingPathComponent("Volume").standardizedFileURL.path else {
            throw VolumeError(message: "SmartDisk couldn’t verify the response for this volume. Refresh its status.")
        }
        if case let .export(destination) = action {
            var info = stat()
            guard status.canMount, lstat(destination.path, &info) == 0,
                  info.st_mode & S_IFMT == S_IFREG, info.st_size > 0 else {
                throw VolumeError(message: "SmartDisk couldn’t confirm the exported recovery image. Check the destination.")
            }
        }
        return status
    }

    // The helper publishes the image with an exclusive rename. Check the chosen
    // path first so invalid destinations never start a potentially lengthy export.
    private static func validateExport(_ destination: URL, outside store: URL) throws {
        guard destination.isFileURL, destination.pathExtension.lowercased() == "raw",
              VolumeLocation.validName(destination.deletingPathExtension().lastPathComponent) else {
            throw VolumeError(message: "Choose a new .raw image name on a local APFS disk.")
        }
        var existing = stat()
        guard lstat(destination.path, &existing) == -1, errno == ENOENT else {
            throw VolumeError(message: "This image already exists or the location is inaccessible. Choose a new name.")
        }
        let folder = destination.deletingLastPathComponent().resolvingSymlinksInPath()
        let values = try folder.resourceValues(forKeys: [.isDirectoryKey, .volumeIsLocalKey, .volumeTypeNameKey])
        guard values.isDirectory == true, values.volumeIsLocal == true, values.volumeTypeName?.lowercased() == "apfs" else {
            throw VolumeError(message: "Choose a folder on a local APFS disk.")
        }
        var relationship: FileManager.URLRelationship = .other
        try FileManager.default.getRelationship(&relationship, ofDirectoryAt: store.resolvingSymlinksInPath(),
                                                 toItemAt: folder)
        guard relationship == .other else {
            throw VolumeError(message: "Export the image outside this volume’s storage folder.")
        }
    }

    private static let responseLimit = 64 * 1024

    /// Keep eject usable on a full disk. Drain both pipes even after their capture
    /// limits, so a verbose helper can finish writing and return its exit status.
    private static func capture(_ process: Process) throws -> (Data, Data) {
        let output = Pipe()
        let errors = Pipe()
        process.standardOutput = output
        process.standardError = errors
        try process.run()
        let readers = [output.fileHandleForReading, errors.fileHandleForReading]
        defer {
            for reader in readers { try? reader.close() }
            process.waitUntilExit()
        }
        var descriptors = readers.map { pollfd(fd: $0.fileDescriptor, events: Int16(POLLIN), revents: 0) }
        var results = [Data(), Data()]
        let limits = [responseLimit + 1, 2_048]
        var buffer = [UInt8](repeating: 0, count: 8192)
        while descriptors.contains(where: { $0.fd >= 0 }) {
            // After exit drain already queued data without waiting for any
            // descendants that may have inherited a write descriptor.
            let running = process.isRunning
            let ready = Darwin.poll(&descriptors, nfds_t(readers.count), running ? 250 : 0)
            if ready < 0 {
                if errno == EINTR { continue }
                throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
            }
            if ready == 0 {
                if running { continue }
                break
            }
            for index in descriptors.indices where descriptors[index].fd >= 0 && descriptors[index].revents != 0 {
                let count = buffer.withUnsafeMutableBytes {
                    Darwin.read(descriptors[index].fd, $0.baseAddress, $0.count)
                }
                if count < 0 {
                    if errno == EINTR || errno == EAGAIN { continue }
                    throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
                }
                if count == 0 { descriptors[index].fd = -1; continue }
                let keep = min(count, limits[index] - results[index].count)
                results[index].append(contentsOf: buffer.prefix(keep))
            }
        }
        return (results[0], results[1])
    }
}
