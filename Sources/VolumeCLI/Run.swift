import CryptoKit
import Darwin
import Foundation
import VolumeSupport

private func environment(_ key: String, _ value: String) throws {
    guard setenv(key, value, 1) == 0 else { throw Problem("Could not set \(key).") }
}

func runCommand(_ argv: UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>,
                workspace: Workspace, cwd: String) throws -> Never {
    guard let program = argv[0], program.pointee != 0 else { throw Problem(usage) }
    let mount = workspace.mountpoint
    guard sd_mount_kind(mount) == 2 else { throw Problem("Mount this volume before running a command.") }
    let pin = try checkedDescriptor(open(mount, O_RDONLY | O_DIRECTORY | O_NOFOLLOW), "Opening the volume")
    defer { close(pin) }
    // Ask the owner to verify device identity while the mount is pinned.
    let snapshot = try JSONDecoder().decode(Snapshot.self, from: control(workspace.root, 1))
    if let error = snapshot.storage_error { throw Problem(error) }
    var held = stat(), current = stat()
    guard snapshot.mounted, !snapshot.cleanup_pending, snapshot.path == workspace.root.path,
          snapshot.id == workspace.profile.id, sd_mount_kind(mount) == 2,
          fstat(pin, &held) == 0, lstat(mount, &current) == 0,
          held.st_dev == current.st_dev, held.st_ino == current.st_ino else {
        throw Problem("The volume changed. Mount this volume before running a command.")
    }
    guard chdir(cwd) == 0 else { throw Problem("Cannot return to the working directory.") }
    // Keep this directory open across exec to prevent an eject under the job.
    guard fcntl(pin, F_SETFD, 0) == 0 else { throw Problem("Cannot hold the volume open.") }
    try environment("SMARTDISK_VOLUME", mount)
    if workspace.profile.id == "builds" {
        let id = SHA256.hash(data: Data(cwd.utf8)).prefix(16).map { String(format: "%02x", $0) }.joined()
        try environment("CARGO_TARGET_DIR", mount + "/cargo/" + id + "/target")
        try environment("CARGO_BUILD_BUILD_DIR", mount + "/cargo/" + id + "/intermediates")
        try environment("GOCACHE", mount + "/go-build")
    }
    signal(SIGPIPE, SIG_DFL)
    execvp(program, argv)
    let error = errno
    throw Problem("Could not run \(String(cString: program)) (\(String(cString: strerror(error)))).")
}
