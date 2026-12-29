import Darwin
import Foundation
import SmartDiskEngine
import SmartDiskKit
import VolumeSupport

private func environment(_ key: String, _ value: String) throws {
    guard setenv(key, value, 1) == 0 else { throw Problem("Could not set \(key).") }
}

/// The parser disallows caller-provided compiler flags. Pass the managed
/// absolute path as a single argument even when the cache name has spaces.
private func runCargo(_ argv: UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>,
                      count: Int, incremental: String?) throws -> Int32 {
    guard let incremental else { return sd_run_cargo(argv) }
    let separator = strdup("--")
    let flag = strdup("-Cincremental=" + incremental)
    defer { free(separator); free(flag) }
    guard let separator, let flag else { throw Problem("Could not prepare the Cargo command.") }
    var args = Array(UnsafeBufferPointer(start: argv, count: count))
    args.append(contentsOf: [separator, flag, nil])
    return sd_run_cargo(&args)
}

// Refuse an existing cache root (or ancestor) that would redirect this
// launch off the volume. The compiler creates any missing directories.
private func checkCachePath(_ relative: String, pin: Int32, device: dev_t) throws {
    var parent = pin
    defer { if parent != pin { close(parent) } }
    for component in relative.split(separator: "/") {
        let next = openat(parent, String(component), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        if next < 0 && errno == ENOENT { return }
        guard next >= 0 else { throw Problem("Choose an accessible cache folder without symbolic links.") }
        if parent != pin { close(parent) }
        parent = next
        var info = stat()
        guard fstat(parent, &info) == 0, info.st_dev == device else {
            throw Problem("The cache folder is not on the selected volume.")
        }
    }
}

/// Choose a single mounted build cache for the entire invocation. APFS sees
/// blocks, so an artifact path selects a volume before the compiler starts.
func runBuild(_ args: [String], engine: String) throws -> Never {
    guard args.count >= 5, let separator = args.firstIndex(of: "--"),
          separator >= 3, separator + 1 < args.count, !args[2].isEmpty,
          !args[2].hasSuffix("/"), !args[2].utf8.split(separator: 47).contains(where: { $0.elementsEqual("..".utf8) }) else {
        throw Problem(usage)
    }
    let original = FileManager.default.currentDirectoryPath
    let artifact = URL(fileURLWithPath: args[2], isDirectory: false).standardizedFileURL
    let end = args[3..<separator].firstIndex(where: { $0.hasPrefix("--") }) ?? separator
    let caches = try BuildCaches(args[end..<separator])
    let plan: BuildPlacement
    if args[1] == "--saved" {
        guard end == 3 else { throw Problem(usage) }
        let domain = "com.itzikiusa.smartdisk.\(engine)"
        let preferences = UserDefaults.standard.persistentDomain(forName: domain) ?? [:]
        plan = try BuildPlacement(artifact: artifact, saved: preferences, language: caches.language)
    } else {
        guard end > 3 else { throw Problem(usage) }
        let rules = try StorageRules.readDocument(at: URL(fileURLWithPath: args[1]))
        plan = try BuildPlacement(artifact: artifact, rules: rules, stores: Array(args[3..<end]),
                                  language: caches.language)
    }

    var selected: Workspace?
    var examined: Set<String> = []
    for path in plan.stores {
        guard let root = try? Workspace.path(path), examined.insert(root.path).inserted,
              sd_mount_kind(root.appendingPathComponent("Volume").path) == 2 else { continue }
        let workspace = try Workspace(root)
        guard workspace.profile.id == plan.policy.extensionID,
              workspace.config.policy == UInt32(plan.policy.codec.rawValue),
              Int(workspace.config.block_size) == plan.policy.blockBytes,
              (workspace.config.shared != 0) == plan.policy.deduplicate else { continue }
        guard selected == nil else {
            throw Problem("Multiple mounted build volumes match. Use run with a specific storage folder.")
        }
        selected = workspace
    }
    guard let selected else {
        let mode = plan.policy.deduplicate ? "on" : "off"
        throw Problem("Mount a \(plan.policy.extensionID) volume using \(plan.policy.codec.title), \(plan.policy.blockBytes / 1024) KiB blocks and deduplication \(mode).")
    }
    guard chdir(selected.root.path) == 0 else { throw Problem("Cannot open the volume folder.") }
    try runCommand(CommandLine.unsafeArgv.advanced(by: separator + 2), workspace: selected, cwd: original, caches: caches)
}

func runCommand(_ argv: UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>,
                workspace: Workspace, cwd: String, caches: BuildCaches) throws -> Never {
    guard let program = argv[0], program.pointee != 0 else { throw Problem(usage) }
    let directories = try caches.directories(profile: workspace.profile.id, project: cwd)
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
          snapshot.codec == Codec(rawValue: UInt8(workspace.config.policy))?.name,
          snapshot.block_bytes == workspace.config.block_size,
          snapshot.shared_blocks == (workspace.config.shared != 0),
          fstat(pin, &held) == 0, lstat(mount, &current) == 0,
          held.st_dev == current.st_dev, held.st_ino == current.st_ino else {
        throw Problem("The volume changed. Mount this volume before running a command.")
    }
    guard chdir(cwd) == 0 else { throw Problem("Cannot return to the working directory.") }
    // Keep this directory open across exec to prevent an eject under the job.
    guard fcntl(pin, F_SETFD, 0) == 0 else { throw Problem("Cannot hold the volume open.") }
    try environment("SMARTDISK_VOLUME", mount)
    for (key, relative) in directories {
        try checkCachePath(relative, pin: pin, device: held.st_dev)
        try environment(key, mount + "/" + relative)
    }
    signal(SIGPIPE, SIG_DFL)
    if let package = caches.packageDirectory {
        var args: [String] = []
        while let value = argv[args.count] {
            guard let argument = String(validatingCString: value) else { throw Problem(usage) }
            args.append(argument)
        }
        let request = try CargoPackageBuild(command: args)
        let result = try request.withCache(directory: package, project: cwd, mount: mount) { settings, incremental in
            for (key, value) in settings { try environment(key, value) }
            let status = try runCargo(argv, count: args.count, incremental: incremental)
            guard status >= 0 else { throw Problem("Could not run Cargo (\(String(cString: strerror(errno)))).") }
            // APFS can report deferred write errors after Cargo exits. Flush
            // the pinned volume before accepting a new native receipt.
            guard chdir(workspace.root.path) == 0 else { throw Problem("Cannot reopen the volume folder.") }
            let flushed = try JSONDecoder().decode(Snapshot.self, from: control(workspace.root, 2))
            if let error = flushed.storage_error { throw Problem(error) }
            guard flushed.mounted, !flushed.cleanup_pending, flushed.path == snapshot.path,
                  flushed.metrics?.errors == 0, chdir(cwd) == 0 else {
                throw Problem("Could not confirm the build cache was saved. Check the volume before reuse.")
            }
            return status
        }
        if result == 0, let path = getenv("CARGO_TARGET_DIR") {
            FileHandle.standardError.write(Data("Verified native target \(String(cString: path))\n".utf8))
        }
        exit(result)
    }
    execvp(program, argv)
    let error = errno
    throw Problem("Could not run \(String(cString: program)) (\(String(cString: strerror(error)))).")
}
