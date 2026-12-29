import Darwin
import Foundation
import ImageStore
import VolumeSupport

let usage = """
Usage: smartdisk-volume create FOLDER (development|builds|databases) SIZE_GiB
              [--codec lz4|lzbitmap|lzfse|raw] [--block-kib 4|8|16|32|64|128]
       smartdisk-volume (mount|status|checkpoint|eject|verify|compact) FOLDER
       smartdisk-volume export FOLDER NEW_IMAGE.raw
       smartdisk-volume run FOLDER -- COMMAND [ARG ...]
"""

func control(_ root: URL, _ command: CChar) throws -> Data {
    let fd = sd_control_call(command)
    if fd >= 0 { return try receiveReply(fd) }
    let error = errno
    if error == ENOENT || error == ECONNREFUSED {
        let transport = root.appendingPathComponent(".transport").path
        let mount = root.appendingPathComponent("Volume").path
        if sd_mount_kind(transport) != 0 || sd_mount_kind(mount) != 0 {
            throw Problem("An attached image has no responsive service. Stop using this volume. Restart your Mac, then verify the volume before mounting it again.")
        }
        if command == 1 {
            let workspace = try Workspace(root)
            try workspace.requireOffline()
            return try workspace.snapshot(mounted: false).json()
        }
    }
    throw Problem("Cannot contact the volume service (\(String(cString: strerror(error)))).")
}

func execute(_ args: [String], helper: String) throws -> Data {
    guard args.count >= 2 else { throw Problem(usage) }
    let action = args[0]
    let root = try Workspace.path(args[1])
    if action == "create" {
        guard args.count >= 4, let size = UInt64(args[3]) else { throw Problem(usage) }
        let workspace = try Workspace.create(root, id: args[2], gib: size, options: VolumeOptions(args.dropFirst(4)))
        guard chdir(root.path) == 0 else { throw Problem("Cannot open the new volume folder.") }
        return try workspace.snapshot(mounted: false).json()
    }
    let destination: URL?
    if action == "export" {
        guard args.count == 3 else { throw Problem(usage) }
        destination = try Workspace.path(args[2])
    } else {
        guard args.count == 2 || action == "run" else { throw Problem(usage) }
        destination = nil
    }
    try Workspace.validate(root.path, directory: true)
    let original = FileManager.default.currentDirectoryPath
    guard chdir(root.path) == 0 else { throw Problem("Cannot open the volume folder.") }
    // Status and Eject must reach a live owner even if the host disk is full
    // or another SQLite connection cannot be opened.
    switch action {
    case "status": return try control(root, 1)
    case "checkpoint": return try control(root, 2)
    case "eject": return try control(root, 3)
    default: break
    }
    let workspace = try Workspace(root)
    switch action {
    case "serve":
        try Service(workspace).run()
        return Data()
    case "mount":
        try workspace.requireOffline()
        let pipe = try checkedDescriptor(sd_launch(helper, root.path), "Starting the volume helper")
        return try receiveReply(pipe)
    case "verify", "compact": return try workspace.withOfflineImage(compact: action == "compact").json()
    case "export":
        guard let destination else { throw Problem(usage) }
        return try workspace.export(to: destination).json()
    case "run":
        guard args.count >= 4, args[2] == "--" else { throw Problem(usage) }
        let snapshot = try JSONDecoder().decode(Snapshot.self, from: control(root, 1))
        if let error = snapshot.storage_error { throw Problem(error) }
        guard snapshot.mounted, !snapshot.cleanup_pending, snapshot.path == root.path else {
            throw Problem("Mount this volume before running a command.")
        }
        guard chdir(original) == 0 else { throw Problem("Cannot return to the working directory.") }
        try runCommand(Array(args.dropFirst(3)), workspace: workspace, cwd: original)
    default: throw Problem(usage)
    }
}

let args = Array(CommandLine.arguments.dropFirst())
if args == ["--version"] {
    print("SmartDisk 0.2.0 \(String(cString: sdi_engine())) \(String(cString: sdi_revision()))")
    exit(0)
}
if args == ["--help"] || args == ["-h"] { print(usage); exit(0) }
let serverMode = args.first == "serve"
if serverMode { signal(SIGHUP, SIG_IGN) }
signal(SIGPIPE, SIG_IGN)
if args.first != "run" { umask(0o077) }
do {
    guard #available(macOS 26.0, *) else { throw Problem("Mounted volumes require macOS 26 or newer.") }
    if serverMode { try check(sd_prepare_shutdown(), "Configuring a clean shutdown") }
    guard let helper = Bundle.main.executableURL?.resolvingSymlinksInPath().path else {
        throw Problem("Could not find the volume helper.")
    }
    let data = try execute(args, helper: helper)
    if !serverMode { FileHandle.standardOutput.write(data + Data([10])) }
} catch {
    if serverMode { sendReply(.failure(error), to: STDOUT_FILENO) }
    else { FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8)) }
    exit(1)
}
