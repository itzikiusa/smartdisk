import CryptoKit
import Darwin
import Foundation
import VolumeSupport

func runCommand(_ args: [String], workspace: Workspace, cwd: String) throws -> Never {
    let mount = workspace.mountpoint
    let pin = try checkedDescriptor(open(mount, O_RDONLY | O_DIRECTORY | O_NOFOLLOW), "Opening the volume")
    guard sd_mount_kind(mount) == 2 else { throw Problem("The volume was ejected.") }
    // Keep this directory open across exec to prevent an eject under the job.
    guard fcntl(pin, F_SETFD, 0) == 0 else { throw Problem("Cannot hold the volume open.") }
    setenv("SMARTDISK_VOLUME", mount, 1)
    if workspace.profile.id == "builds" {
        let id = SHA256.hash(data: Data(cwd.utf8)).prefix(16).map { String(format: "%02x", $0) }.joined()
        setenv("CARGO_TARGET_DIR", mount + "/cargo/" + id + "/target", 1)
        setenv("CARGO_BUILD_BUILD_DIR", mount + "/cargo/" + id + "/intermediates", 1)
        setenv("GOCACHE", mount + "/go-build", 1)
    }
    let pointers = args.map { strdup($0) } + [nil]
    signal(SIGPIPE, SIG_DFL)
    _ = pointers.withUnsafeBufferPointer { execvp(args[0], $0.baseAddress!) }
    throw Problem("Could not run \(args[0]) (\(String(cString: strerror(errno)))).")
}
