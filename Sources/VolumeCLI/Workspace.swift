import Foundation
import Darwin
import ImageStore
import SmartDiskEngine
import SmartDiskKit
import VolumeSupport

/// Optional creation-time overrides for comparing codecs on separate,
/// disposable volumes. A live volume is never reinterpreted with a new policy.
struct VolumeOptions {
    var codec: Codec?
    var blockBytes: UInt32?
    var deduplicate: Bool?

    init(_ flags: ArraySlice<String>) throws {
        var values = flags.makeIterator()
        while let flag = values.next() {
            guard let argument = values.next() else { throw Problem(usage) }
            switch flag {
            case "--codec" where codec == nil:
                guard let value = Codec.allCases.first(where: { $0.name == argument }) else {
                    throw Problem("Choose " + Codec.available.map(\.name).joined(separator: ", ") + ".")
                }
                guard value.isAvailable else { throw Problem("This codec requires macOS 27 or later.") }
                codec = value
            case "--block-kib" where blockBytes == nil:
                guard let kib = UInt32(argument), (4...128).contains(kib), kib.nonzeroBitCount == 1 else {
                    throw Problem("Choose 4, 8, 16, 32, 64 or 128 KiB.")
                }
                blockBytes = kib * 1024
            case "--dedup" where deduplicate == nil:
                guard argument == "on" || argument == "off" else {
                    throw Problem("Choose --dedup on or --dedup off.")
                }
                deduplicate = argument == "on"
            default: throw Problem(usage)
            }
        }
    }
}

/// Helper-only counters. Reported on the same control socket as usage, so
/// measurements include both C storage I/O and the selected engine. The
/// compiler, UI and other processes are outside this process's resource use.
struct VolumeMetrics: Codable {
    let user_cpu_us: Int64
    let system_cpu_us: Int64
    let peak_rss_bytes: Int64
    // Gauges over all allocator zones in the helper. Keep them optional for
    // commands issued to a volume still served by an earlier build.
    let heap_bytes_in_use, heap_blocks_in_use, heap_bytes_allocated: UInt64?
    let reads, writes, read_bytes, written_bytes, syncs, commits, errors: UInt64
    let encoding_fallbacks: UInt64?
    let reuse_checks, reused_blocks: UInt64?
    let first_error, first_operation, first_stage, first_sqlite: Int32?
    let first_offset, first_length: UInt64?
    // Cumulative uptime, with nesting described by SDImageCounters. Older
    // mounted helpers omit these keys, distinct from a zero-duration sample.
    let read_ns, write_ns, commit_ns, save_ns, fetch_ns: UInt64?
    let write_fetch_ns, encode_ns, checkpoint_ns, write_commit_ns: UInt64?

    init?(_ backend: OpaquePointer?) {
        guard let backend else { return nil }
        let counters = sdi_counters(backend)
        var usage = rusage()
        guard getrusage(RUSAGE_SELF, &usage) == 0 else { return nil }
        func micros(_ time: timeval) -> Int64 { Int64(time.tv_sec) * 1_000_000 + Int64(time.tv_usec) }
        user_cpu_us = micros(usage.ru_utime)
        system_cpu_us = micros(usage.ru_stime)
        peak_rss_bytes = Int64(usage.ru_maxrss)
        var heap = malloc_statistics_t()
        malloc_zone_statistics(nil, &heap)
        heap_bytes_in_use = UInt64(heap.size_in_use)
        heap_blocks_in_use = UInt64(heap.blocks_in_use)
        heap_bytes_allocated = UInt64(heap.size_allocated)
        reads = counters.reads
        writes = counters.writes
        read_bytes = counters.read_bytes
        written_bytes = counters.written_bytes
        syncs = counters.syncs
        commits = counters.commits
        errors = counters.errors
        encoding_fallbacks = counters.encoding_fallbacks
        reuse_checks = counters.reuse_checks
        reused_blocks = counters.reused_blocks
        first_error = counters.first_error
        first_operation = counters.first_operation
        first_stage = counters.first_stage
        first_sqlite = counters.first_sqlite
        first_offset = counters.first_offset
        first_length = counters.first_length
        read_ns = counters.read_ns
        write_ns = counters.write_ns
        commit_ns = counters.commit_ns
        save_ns = counters.save_ns
        fetch_ns = counters.fetch_ns
        write_fetch_ns = counters.write_fetch_ns
        encode_ns = counters.encode_ns
        checkpoint_ns = counters.checkpoint_ns
        write_commit_ns = counters.write_commit_ns
    }
}

/// Keep the first failed request visible even if a retry or the final flush
/// succeeds. The address is an offset inside the virtual disk, never a path.
func storageFailure(_ counters: SDImageCounters) -> String? {
    let recent = counters.fatal_error != 0 ? counters.fatal_error : counters.last_error
    let code = counters.first_error != 0 ? counters.first_error : recent
    guard code != 0 || counters.errors != 0 else { return nil }
    let operation = [1: "read", 2: "write", 3: "sync", 4: "checkpoint"][Int(counters.first_operation)] ?? "I/O"
    let stage = [1: "SQLite", 2: "integrity check", 3: "block engine", 4: "host disk", 5: "transaction"][Int(counters.first_stage)]
    let whereAt = counters.first_length > 0 ? " at byte \(counters.first_offset) for \(counters.first_length) bytes" : ""
    let source = stage.map { " during \($0)" } ?? ""
    let sql = counters.first_sqlite != 0 ? ", SQLite code \(counters.first_sqlite)" : ""
    let advice = code == ENOSPC || recent == ENOSPC ? " Free space on the host disk." : ""
    let reason = String(cString: strerror(code == 0 ? EIO : code))
    return "Storage \(operation) failed\(whereAt)\(source) (\(reason)\(sql)).\(advice)"
}

struct Snapshot: Codable {
    let engine: String
    let engine_build: String
    let metrics: VolumeMetrics?
    let path: String
    let id: String
    let mounted: Bool
    let cleanup_pending: Bool
    let verification_required: Bool
    let recovery_notice: String?
    let storage_error: String?
    let mountpoint: String
    let capacity_bytes: UInt64
    let physical_bytes: Int64
    let used_bytes: UInt64?
    let block_bytes: UInt32
    let codec: String
    let shared_blocks: Bool
    let host_available_bytes: UInt64
    var sharing: BlockSharing?

    func json() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(self)
    }
}

struct Workspace {
    let root: URL
    let config: SDImageConfig
    let profile: any StorageExtension
    private let hadJournalData: Bool
    var image: String { root.appendingPathComponent("image.sdb").path }
    var transport: String { root.appendingPathComponent(".transport").path }
    var mountpoint: String { root.appendingPathComponent("Volume").path }

    /// Resolve parents once. Do not accept a symlink as the store or as an image.
    static func path(_ input: String) throws -> URL {
        guard !input.isEmpty, !input.utf8.contains(0) else { throw Problem("Choose a folder.") }
        let requested = URL(fileURLWithPath: input, isDirectory: true).standardizedFileURL
        guard requested.path != "/" else { throw Problem("Choose a dedicated SmartDisk folder.") }
        // Foundation can shorten /private/var to /var, a symlink rejected
        // by SQLite NOFOLLOW. Keep the physical spelling used by getmntinfo.
        guard let resolved = realpath(requested.deletingLastPathComponent().path, nil) else {
            throw Problem("The parent folder does not exist or is inaccessible.")
        }
        defer { free(resolved) }
        let parent = URL(fileURLWithPath: String(cString: resolved), isDirectory: true)
        guard try parent.resourceValues(forKeys: [.volumeIsLocalKey]).volumeIsLocal == true else {
            throw Problem("Choose a folder on a local drive.")
        }
        return parent.appendingPathComponent(requested.lastPathComponent, isDirectory: true)
    }

    static func validate(_ path: String, directory: Bool) throws {
        var info = stat()
        guard lstat(path, &info) == 0, info.st_uid == geteuid(),
              info.st_mode & S_IFMT == (directory ? S_IFDIR : S_IFREG),
              info.st_mode & 0o077 == 0, directory || info.st_nlink == 1 else {
            throw Problem("Expected a private SmartDisk \(directory ? "folder" : "file") owned by this user.")
        }
    }

    init(_ root: URL) throws {
        self.root = root
        try Self.validate(root.path, directory: true)
        let database = root.appendingPathComponent("image.sdb").path
        try Self.validate(database, directory: false)
        var journalData = false
        for suffix in ["-wal", "-shm", "-journal"] {
            var st = stat()
            if lstat(database + suffix, &st) == 0 {
                try Self.validate(database + suffix, directory: false)
                if suffix == "-wal" && st.st_size > 32 { journalData = true }
            }
            else if errno != ENOENT { throw Problem("Cannot validate the image side files.") }
        }
        // Inspect this before SQLite can create an empty WAL during open.
        hadJournalData = journalData
        var config = SDImageConfig()
        let described = sdi_describe(database, &config)
        if described == ENOTSUP { throw Problem("This volume's codec requires macOS 27 or later.") }
        try check(described, "Reading the volume configuration")
        guard let profile = Registry.standard.extensions.first(where: { $0.volumeID == config.profile }) else { throw Problem("Unknown storage profile.") }
        self.config = config
        self.profile = profile
    }

    static func create(_ root: URL, id: String, gib: UInt64, options: VolumeOptions) throws -> Workspace {
        guard let profile = Registry.standard.extensions.first(where: { $0.id == id }),
              let number = profile.volumeID else {
            throw Problem("Choose a registered volume extension.")
        }
        guard (1...4096).contains(gib) else { throw Problem("Choose a capacity of 1 to 4096 GiB.") }
        var info = stat()
        guard lstat(root.path, &info) != 0, errno == ENOENT else {
            throw Problem("Choose a new folder. The destination already exists or is inaccessible.")
        }
        let staging = root.deletingLastPathComponent().appendingPathComponent(".smartdisk-\(UUID().uuidString)")
        guard mkdir(staging.path, 0o700) == 0 else { throw Problem("Could not create the private staging folder.") }
        var published = false
        defer {
            // This fresh staging directory has never been mounted or exposed to the user.
            if !published { try? FileManager.default.removeItem(at: staging) }
        }
        let config = SDImageConfig(
            capacity: gib << 30, block_size: options.blockBytes ?? UInt32(profile.blockBytes),
            policy: UInt32((options.codec ?? profile.codec).rawValue),
            shared: (options.deduplicate ?? profile.sharesBlocks) ? 1 : 0, profile: number)
        let seed = staging.appendingPathComponent("seed.raw")
        try DiskTool.run(["image", "create", "blank", "--format", "RAW", "--fs", "APFS",
                          "--size", "\(gib)GiB", "--volumeName", "SmartDisk-\(id)", seed.path])
        let database = staging.appendingPathComponent("image.sdb").path
        var handle: OpaquePointer?
        try check(sdi_create(database, config, &handle), "Creating backing storage")
        let copied = sdi_import_seed(handle, seed.path)
        let verified = copied == 0 ? sdi_verify(handle) : 0
        let closed = sdi_close(handle)
        try check(copied, "Importing the sparse APFS seed")
        try check(verified, "Checking initial image blocks")
        try check(closed, "Closing the new volume")
        try FileManager.default.removeItem(at: seed)
        if mkdir(staging.appendingPathComponent(".transport").path, 0o700) != 0 {
            throw Problem("Cannot create the local transport folder.")
        }
        try check(sd_exclusive_rename(staging.path, root.path), "Publishing the volume folder")
        published = true
        return try Workspace(root)
    }

    func requireOffline() throws {
        guard sd_mount_kind(transport) == 0 && sd_mount_kind(mountpoint) == 0 else {
            throw Problem("This volume is still attached. Eject it before continuing.")
        }
    }

    func requiresVerification() throws -> Bool {
        switch sd_recovery_state() {
        case 0: return false
        case 1: return true
        default: throw Problem("The verification marker is invalid. Preserve the entire folder for recovery.")
        }
    }

    func export(to destination: URL) throws -> Snapshot {
        let output = destination.path
        var existing = stat()
        guard destination.pathExtension.lowercased() == "raw",
              !output.hasPrefix(root.path + "/"), lstat(output, &existing) != 0, errno == ENOENT else {
            throw Problem("Choose a new .raw file on an APFS disk outside the storage folder.")
        }
        let parent = destination.deletingLastPathComponent()
        let staging = parent.appendingPathComponent(".smartdisk-export-\(UUID().uuidString)")
        guard mkdir(staging.path, 0o700) == 0 else { throw Problem("Cannot create the export folder.") }
        let temporary = staging.appendingPathComponent("image.raw").path
        defer {
            // Only clean up our unpublished scratch image and its empty directory.
            unlink(temporary)
            rmdir(staging.path)
        }
        let state = try withOfflineImage(compact: false, export: temporary)
        try check(sd_exclusive_rename(temporary, output), "Publishing the verified recovery image")
        return state
    }

    func withOfflineImage(compact: Bool, export: String? = nil) throws -> Snapshot {
        let lock = try checkedDescriptor(sd_owner_lock(), "Opening the volume exclusively")
        defer { close(lock) }
        try requireOffline()
        let interrupted = try requiresVerification()
        if !interrupted {
            try check(sd_mark_active(), "Recording pending verification")
        }
        var imageStore: OpaquePointer?
        try check(sdi_open(image, &imageStore), "Opening the image")
        let verify = sdi_verify(imageStore)
        // Counting distinct objects scans the image. Keep this out of
        // live status, checkpoints and the path that serves compiler I/O.
        let measure = verify == 0 && !compact && export == nil
        var totals = SDISharing()
        let measured = measure ? sdi_sharing(imageStore, &totals) : 0
        let result = compact && verify == 0 ? sdi_compact(imageStore) : 0
        let finalCheck = compact && verify == 0 && result == 0 ? sdi_verify(imageStore) : 0
        let exported = export.map { verify == 0 ? sdi_export(imageStore, $0) : 0 } ?? 0
        let closed = sdi_close(imageStore)
        try check(verify, "Verifying the stored blocks")
        try check(measured, "Measuring shared blocks")
        try check(result, "Reclaiming empty backing pages")
        try check(finalCheck, "Checking the compacted image")
        try check(closed, "Closing the image")
        try check(exported, "Exporting the recovery image")
        let counts = measure ? try BlockSharing(slots: totals.slots, objects: totals.objects,
                                                storedBytes: totals.stored_bytes, unsharedBytes: totals.unshared_bytes) : nil
        try check(sd_mark_clean(), "Completing verification")
        var state = try snapshot(mounted: false, interrupted: interrupted)
        state.sharing = counts
        return state
    }

    func snapshot(mounted: Bool, cleanupPending: Bool = false, backend: OpaquePointer? = nil,
                  storageError: String? = nil, interrupted: Bool = false) throws -> Snapshot {
        var total: Int64 = 0
        for suffix in ["", "-wal", "-shm", "-journal"] {
            var info = stat()
            guard lstat(image + suffix, &info) == 0 else {
                if !suffix.isEmpty && errno == ENOENT { continue }
                throw Problem("Cannot measure the backing files.")
            }
            total += Int64(info.st_blocks) * 512
        }
        var host = statfs()
        guard statfs(root.path, &host) == 0 else { throw Problem("Cannot measure available host space.") }
        var used: UInt64?
        if mounted {
            guard sd_mount_kind(mountpoint) == 2 else { throw Problem("The volume is no longer attached.") }
            var volume = statfs()
            guard statfs(mountpoint, &volume) == 0 else { throw Problem("Cannot measure the mounted volume.") }
            used = (volume.f_blocks - min(volume.f_blocks, volume.f_bfree)) * UInt64(volume.f_bsize)
        }
        let problem = storageError ?? backend.flatMap { store -> String? in
            guard let message = storageFailure(sdi_counters(store)) else { return nil }
            return "\(message) Stop writing, eject and verify. Check affected files against a backup."
        }
        let pending = try !mounted && !cleanupPending && requiresVerification()
        let notice: String?
        if pending || interrupted {
            let evidence = hadJournalData
                ? "The previous session may have been interrupted."
                : "The interrupted session has no recorded journal data. This can follow a checkpoint or a missing journal."
            let action = pending ? " Preserve a copy of the entire folder before choosing Verify." : ""
            notice = evidence + action + " Compare recent files with a backup. Verification only checks the data still present."
        } else {
            notice = nil
        }
        return Snapshot(engine: String(cString: sdi_engine()), engine_build: String(cString: sdi_revision()),
                        metrics: VolumeMetrics(backend), path: root.path, id: profile.id,
                        mounted: mounted, cleanup_pending: cleanupPending || problem != nil,
                        verification_required: pending, recovery_notice: notice, storage_error: problem, mountpoint: mountpoint,
                        capacity_bytes: config.capacity, physical_bytes: total, used_bytes: used,
                        block_bytes: config.block_size, codec: String(describing: Codec(rawValue: UInt8(config.policy))!),
                        shared_blocks: config.shared != 0, host_available_bytes: host.f_bavail * UInt64(host.f_bsize))
    }
}
