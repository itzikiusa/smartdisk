import Darwin
import Foundation
import ImageStore
import LocalTransport
import VolumeSupport

private let failurePrefix = UInt8(ascii: "!")

func sendReply(_ result: Result<Data, Error>, to fd: Int32) {
    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
    defer { try? handle.close() }
    switch result {
    case .success(let data): try? handle.write(contentsOf: data)
    case .failure(let error): try? handle.write(contentsOf: Data("!\(error.localizedDescription)".utf8))
    }
}

func receiveReply(_ fd: Int32) throws -> Data {
    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? handle.close() }
    var reply = Data()
    while let chunk = try handle.read(upToCount: 8192), !chunk.isEmpty {
        reply.append(chunk)
        guard reply.count < 65536 else { throw Problem("Invalid response from the volume helper.") }
    }
    if reply.first == failurePrefix { throw Problem(String(decoding: reply.dropFirst(), as: UTF8.self)) }
    guard (try? JSONDecoder().decode(Snapshot.self, from: reply)) != nil else {
        throw Problem("The volume helper stopped without returning its status.")
    }
    return reply
}

/// An independent process owns each mounted volume. Stopping the Mac app does
/// not invalidate file descriptors held by a compiler or database process.
final class Service {
    let workspace: Workspace
    private var backend: OpaquePointer?
    private var server: OpaquePointer?
    private var mountedDevice: MountedDevice?
    private var closing = false

    init(_ workspace: Workspace) { self.workspace = workspace }

    private struct MountedDevice: Equatable {
        let device: dev_t
        let uuid: String
        let name: String

        init(_ path: String) throws {
            var file = stat()
            var fs = statfs()
            let location = URL(fileURLWithPath: path, isDirectory: true)
            guard sd_mount_kind(path) == 2, lstat(path, &file) == 0, statfs(path, &fs) == 0,
                  let id = try location.resourceValues(forKeys: [.volumeUUIDStringKey]).volumeUUIDString,
                  !id.isEmpty else {
                throw Problem("Cannot confirm the identity of the mounted APFS volume.")
            }
            name = withUnsafePointer(to: &fs.f_mntfromname) {
                String(cString: UnsafeRawPointer($0).assumingMemoryBound(to: CChar.self))
            }
            guard name.hasPrefix("/dev/disk") else { throw Problem("Unexpected APFS device.") }
            device = file.st_dev
            uuid = id
        }
    }

    private func attach() throws {
        try workspace.requireOffline()
        guard try !workspace.requiresVerification() else {
            throw Problem("A previous operation did not finish cleanly. Verify this volume before mounting it.")
        }
        try Workspace.validate(workspace.transport, directory: true)
        var existing = stat()
        if lstat(workspace.mountpoint, &existing) == 0 {
            try Workspace.validate(workspace.mountpoint, directory: true)
            guard try FileManager.default.contentsOfDirectory(atPath: workspace.mountpoint).isEmpty else {
                throw Problem("The Volume folder contains local files. Move them before mounting.")
            }
        } else if errno != ENOENT {
            throw Problem("Cannot inspect the mount point.")
        }
        try check(sd_mark_active(), "Recording an active volume")
        try check(sdi_open(workspace.image, &backend), "Opening the backing image")
        guard let backend else { throw Problem("The image could not be opened.") }
        server = sd_transport_start(workspace.config.capacity, UnsafeMutableRawPointer(backend),
                                    sdi_read, sdi_write_with_task, sdi_sync)
        guard let server else { throw Problem("Could not start the private local transport.") }
        try check(sd_transport_mount(server, workspace.transport), "Mounting the private image transport")
        try DiskTool.run(["image", "attach", "--nobrowse", "--mountPoint", workspace.mountpoint,
                          workspace.transport + "/disk.raw"])
        mountedDevice = try MountedDevice(workspace.mountpoint)
        guard access(workspace.mountpoint, W_OK) == 0 else { throw Problem("The mounted volume is read-only.") }
    }

    private func isAttached() throws -> Bool {
        if let server, sd_transport_healthy(server) == 0 {
            throw Problem("The local transport stopped responding. Stop using this volume and retry Eject. If the problem persists, restart your Mac and verify the volume.")
        }
        let kind = sd_mount_kind(workspace.mountpoint)
        if kind == 0 { return false }
        guard kind == 2, let mountedDevice,
              try MountedDevice(workspace.mountpoint) == mountedDevice else {
            throw Problem("The mounted device changed or could not be identified. Check the device in Disk Utility and eject it there before retrying Eject in SmartDisk.")
        }
        return true
    }

    private func checkpoint() throws {
        guard try isAttached() else { throw Problem("The volume was detached externally. Complete Eject first.") }
        try check(sd_flush_volume(workspace.mountpoint), "Flushing APFS")
        try check(sdi_checkpoint(backend), "Flushing the backing image")
    }

    private func detach() throws {
        if try isAttached() {
            // Never force an eject or tear the transport down under a busy image.
            // A failed commit is permanently latched. It cannot be recovered
            // by retrying the same checkpoint. Still allow an ordinary OS
            // eject. The marker and final error below preserve the failure.
            if sdi_counters(backend).fatal_error == 0 {
                do { try checkpoint() }
                catch { if sdi_counters(backend).fatal_error == 0 { throw error } }
            }
            // Flushing can take seconds. Address the captured device only
            // after checking that the mount still belongs to this service.
            if try isAttached(), let mountedDevice {
                try DiskTool.run(["eject", mountedDevice.name])
            }
            guard sd_mount_kind(workspace.mountpoint) == 0 else { throw Problem("APFS is still attached.") }
        }
        closing = true
        if let server {
            try check(sd_transport_unmount(server), "Unmounting the local transport")
            try check(sd_transport_stop(server), "Stopping the local transport")
            self.server = nil
        }
        if let backend {
            let flushed = sdi_checkpoint(backend)
            let counters = sdi_counters(backend)
            if flushed == EBUSY && counters.fatal_error == 0 {
                throw Problem("The backing store is busy. Retry Eject after the other operation finishes.")
            }
            let closed = sdi_close(backend)
            self.backend = nil
            if flushed != 0 || closed != 0 {
                let code = flushed != 0 ? flushed : closed
                let first = storageFailure(counters).map { " \($0)" } ?? ""
                throw Problem("Final storage flush failed (\(String(cString: strerror(code)))).\(first) Keep the backing folder and verify the image before reuse.")
            }
            if let detail = storageFailure(counters) {
                throw Problem("Ejected after a storage error. \(detail) Keep the backing folder, verify the image and check recent writes against a backup.")
            }
            try check(sd_mark_clean(), "Recording a clean eject")
        }
    }

    func run() throws {
        var lock = try checkedDescriptor(sd_owner_lock(), "Locking this volume")
        defer { if lock >= 0 { close(lock) } }
        try workspace.requireOffline()
        let listener = try checkedDescriptor(sd_listener(), "Starting the private control socket")
        var listening = true
        defer { if listening { sd_finish_listening(listener) } }
        do {
            try attach()
            sendReply(.success(try workspace.snapshot(mounted: true, backend: backend).json()), to: STDOUT_FILENO)
        } catch {
            // A failed attach can still leave a live image. Retain its server
            // if the OS will not release it, so a later eject can retry safely.
            let original = error
            do { try detach() } catch {
                if server != nil || backend != nil {
                    sendReply(.failure(Problem("\(original.localizedDescription) Cleanup is pending. Retry Eject.")),
                              to: STDOUT_FILENO)
                    return try serve(listener, listening: &listening, lock: &lock)
                }
                throw Problem("\(original.localizedDescription) \(error.localizedDescription)")
            }
            throw original
        }
        try serve(listener, listening: &listening, lock: &lock)
    }

    private func serve(_ listener: Int32, listening: inout Bool, lock: inout Int32) throws {
        while true {
            var command: CChar = 0
            let fd = sd_accept_command(listener, &command)
            if fd == -1 { continue }
            let result: Result<Data, Error> = Result {
                switch command {
                case 1: break
                case 2:
                    try checkpoint()
                    // A successful flush cannot repair an earlier rejected
                    // request. The public checkpoint must fail for shell callers
                    // too. Internal eject can still flush any remaining writes.
                    if let detail = storageFailure(sdi_counters(backend)) {
                        throw Problem("\(detail) Stop writing, eject and verify. Check recent writes against a backup.")
                    }
                case 3:
                    try detach()
                default: throw Problem("Unknown volume request.")
                }
                let mounted: Bool
                do { mounted = try isAttached() }
                catch where command == 1 {
                    return try workspace.snapshot(mounted: false, cleanupPending: true, backend: backend,
                                                  storageError: error.localizedDescription).json()
                }
                return try workspace.snapshot(mounted: mounted, cleanupPending: command != 3 && (!mounted || closing),
                                              backend: backend).json()
            }
            // A failed close consumes the handle. End this service and retain
            // the marker, so a second eject can never claim that flush worked.
            if command == 3 && backend == nil && server == nil {
                sd_finish_listening(listener)
                listening = false
                close(lock)
                lock = -1
            }
            if fd >= 0 { sendReply(result, to: fd) }
            // Startup stdout is already closed and could now be reused. A
            // failed terminal signal shutdown must still exit unsuccessfully.
            if !listening, fd == -2, case .failure = result { exit(1) }
            if !listening { return }
        }
    }
}
