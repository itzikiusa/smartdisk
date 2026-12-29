import Darwin
import Foundation

struct VolumeStatus: Decodable, Sendable {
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
    let cleanupPending: Bool?
    let verificationRequired: Bool?

    var needsEject: Bool { mounted || cleanupPending == true }
    var accessible: Bool { mounted && cleanupPending != true }
    var canMount: Bool { !needsEject && verificationRequired != true }

    private enum CodingKeys: String, CodingKey {
        case engine, path, id, mounted, mountpoint
        case capacityBytes = "capacity_bytes"
        case physicalBytes = "physical_bytes"
        case usedBytes = "used_bytes"
        case hostAvailableBytes = "host_available_bytes"
        case blockBytes = "block_bytes"
        case codec
        case sharedBlocks = "shared_blocks"
        case cleanupPending = "cleanup_pending"
        case verificationRequired = "verification_required"
    }
}

enum VolumeAction: Sendable {
    case create(extensionID: String, gib: Int)
    case status
    case mount
    case eject
    case verify

    func arguments(path: String) -> [String] {
        switch self {
        case let .create(id, size): ["create", path, id, String(size)]
        case .status: ["status", path]
        case .mount: ["mount", path]
        case .eject: ["eject", path]
        case .verify: ["verify", path]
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
        if case .create = action {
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
        return status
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
