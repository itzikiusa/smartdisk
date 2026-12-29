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
    private var mountedDevice: dev_t?
    private var closing = false

    init(_ workspace: Workspace) { self.workspace = workspace }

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
                                    sdi_read, sdi_write, sdi_sync)
        guard let server else { throw Problem("Could not start the private local transport.") }
        try check(sd_transport_mount(server, workspace.transport), "Mounting the private image transport")
        try DiskTool.run(["image", "attach", "--nobrowse", "--mountPoint", workspace.mountpoint,
                          workspace.transport + "/disk.raw"])
        var info = stat()
        guard sd_mount_kind(workspace.mountpoint) == 2, lstat(workspace.mountpoint, &info) == 0 else {
            throw Problem("Disk Utility did not mount the expected APFS volume.")
        }
        mountedDevice = info.st_dev
        guard access(workspace.mountpoint, W_OK) == 0 else { throw Problem("The mounted volume is read-only.") }
    }

    private func isAttached() throws -> Bool {
        if let server, sd_transport_healthy(server) == 0 {
            throw Problem("The local transport stopped responding. Stop using this volume and retry Eject. If the problem persists, restart your Mac and verify the volume.")
        }
        let kind = sd_mount_kind(workspace.mountpoint)
        if kind == 0 { return false }
        var info = stat()
        guard kind == 2, let mountedDevice, lstat(workspace.mountpoint, &info) == 0,
              info.st_dev == mountedDevice else {
            throw Problem("The mounted device changed. SmartDisk left it attached.")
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
            try checkpoint()
            try DiskTool.run(["eject", workspace.mountpoint])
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
            if flushed == EBUSY {
                throw Problem("The backing store is busy. Retry Eject after the other operation finishes.")
            }
            let closed = sdi_close(backend)
            self.backend = nil
            if flushed != 0 || closed != 0 {
                let code = flushed != 0 ? flushed : closed
                throw Problem("Final storage flush failed (\(String(cString: strerror(code)))). Keep the backing folder and verify the image before reuse.")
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
                case 2: try checkpoint()
                case 3:
                    try detach()
                default: throw Problem("Unknown volume request.")
                }
                let mounted = try isAttached()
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
