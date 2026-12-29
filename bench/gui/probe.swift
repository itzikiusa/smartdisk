// Run from the repository root with xcrun swift bench/gui/probe.swift --run.
#if os(macOS)
import AppKit
import Darwin
import Foundation

struct ProbeError: Error {
    let message: String
    init(_ message: String) { self.message = message }
}

struct Target {
    let engine: String
    let identifier: String
    let directory: URL
    let executable: URL

    init(_ engine: String, in build: URL) throws {
        self.engine = engine
        identifier = "com.itzikiusa.smartdisk." + engine
        directory = build.appendingPathComponent("SmartDisk-\(engine.capitalized).app", isDirectory: true)
        executable = directory.appendingPathComponent("Contents/MacOS/SmartDisk")
        guard directory.resolvingSymlinksInPath().path == directory.path,
              executable.resolvingSymlinksInPath().path == executable.path,
              let bundle = Bundle(url: directory), bundle.bundleIdentifier == identifier,
              bundle.executableURL?.path == executable.path,
              FileManager.default.isExecutableFile(atPath: executable.path),
              try directory.resourceValues(forKeys: [.quarantinePropertiesKey]).quarantineProperties == nil else {
            throw ProbeError("Expected an unquarantined local SmartDisk \(engine) bundle.")
        }
    }

    func sizes() throws -> [String: Int] {
        func bytes(_ url: URL) throws -> Int {
            let info = try url.resourceValues(forKeys: [.isRegularFileKey, .isDirectoryKey, .fileSizeKey, .isSymbolicLinkKey])
            if info.isSymbolicLink == true { throw ProbeError("Unexpected link in the local build.") }
            if info.isRegularFile == true, let size = info.fileSize { return size }
            guard info.isDirectory == true else { throw ProbeError("Unexpected file in the local build.") }
            let files = try FileManager.default.contentsOfDirectory(at: url, includingPropertiesForKeys: nil)
            return try files.reduce(0) { try $0 + bytes($1) }
        }
        return try ["bundle_bytes": bytes(directory), "executable_bytes": bytes(executable),
                    "helper_bytes": bytes(directory.appendingPathComponent("Contents/MacOS/smartdisk-volume"))]
    }
}

struct Sample: Encodable {
    let round: Int
    let engine: String
    let startup_ms: Double
    let startup_cpu_ms: Double
    let idle_window_ms: Double
    let idle_cpu_ms: Double
    let idle_rss_bytes: UInt64
}

struct Report: Encodable {
    let rounds: Int
    let sizes: [String: [String: Int]]
    let samples: [Sample]
}

func now() -> Double { ProcessInfo.processInfo.systemUptime }
func milliseconds(_ seconds: Double) -> Double { (seconds * 1_000_000).rounded() / 1_000 }

// NSRunningApplication updates its state as the main run loop advances.
func pump(_ seconds: Double = 0.004) {
    RunLoop.main.run(until: Date(timeIntervalSinceNow: seconds))
}

func executablePath(_ pid: pid_t) -> String? {
    var path = [UInt8](repeating: 0, count: 4096)
    let length = path.withUnsafeMutableBytes { proc_pidpath(pid, $0.baseAddress, UInt32($0.count)) }
    guard length > 0 else { return nil }
    return String(decoding: path.prefix(while: { $0 != 0 }), as: UTF8.self)
}

func preflight(_ targets: [Target]) throws -> Set<pid_t> {
    let existing = NSWorkspace.shared.runningApplications
    for target in targets {
        guard NSRunningApplication.runningApplications(withBundleIdentifier: target.identifier).isEmpty,
              !existing.contains(where: { $0.executableURL?.path == target.executable.path }) else {
            throw ProbeError("A SmartDisk application is already running. No existing application was stopped.")
        }
    }
    // Also exclude pre-existing PIDs that have not registered with LaunchServices yet.
    var pids = [pid_t](repeating: 0, count: 32768)
    let count = pids.withUnsafeMutableBytes { proc_listallpids($0.baseAddress, Int32($0.count)) }
    guard count > 0, Int(count) < pids.count else { throw ProbeError("Cannot establish the pre-launch PID set.") }
    let prior = Set(pids.prefix(Int(count)))
    var name = [UInt8](repeating: 0, count: 64)
    for pid in prior where pid > 1 {
        let length = name.withUnsafeMutableBytes { proc_name(pid, $0.baseAddress, UInt32($0.count)) }
        if length > 0, name.prefix(while: { $0 != 0 }).elementsEqual("SmartDisk".utf8),
           let path = executablePath(pid), targets.contains(where: { $0.executable.path == path }) {
            throw ProbeError("A SmartDisk executable is already running. No existing process was stopped.")
        }
    }
    return prior
}

// The launch completion arrives on a concurrent queue. Never infer ownership
// by finding an app with a matching name after a timeout.
final class Reply: @unchecked Sendable {
    private let lock = NSLock()
    private var result: Result<NSRunningApplication, ProbeError>?

    func finish(_ app: NSRunningApplication?) {
        lock.lock()
        defer { lock.unlock() }
        if let app { result = .success(app) }
        else { result = .failure(ProbeError("LaunchServices rejected the request.")) }
    }

    func poll() throws -> NSRunningApplication? {
        lock.lock()
        defer { lock.unlock() }
        return try result?.get()
    }
}

struct Reading {
    let birth: UInt64
    let rss: UInt64
    let cpu: Double

    init(_ app: NSRunningApplication, pid: pid_t, target: Target) throws {
        var info = proc_taskallinfo()
        let size = Int32(MemoryLayout<proc_taskallinfo>.size)
        guard !app.isTerminated, app.processIdentifier == pid,
              NSRunningApplication(processIdentifier: pid)?.isEqual(app) == true,
              app.bundleIdentifier == target.identifier, app.bundleURL?.path == target.directory.path,
              app.executableURL?.path == target.executable.path, executablePath(pid) == target.executable.path,
              proc_pidinfo(pid, PROC_PIDTASKALLINFO, 0, &info, size) == size,
              info.pbsd.pbi_pid == UInt32(pid), info.pbsd.pbi_uid == geteuid() else {
            throw ProbeError("Cannot verify the exact application, user and process. No quit request sent.")
        }
        birth = info.pbsd.pbi_start_tvsec * 1_000_000 + info.pbsd.pbi_start_tvusec
        rss = info.ptinfo.pti_resident_size
        var timebase = mach_timebase_info_data_t()
        mach_timebase_info(&timebase)
        let ticks = info.ptinfo.pti_total_user + info.ptinfo.pti_total_system
        cpu = Double(ticks) * Double(timebase.numer) / Double(timebase.denom) / 1_000_000_000
    }
}

func sample(_ target: Target, round: Int, targets: [Target]) throws -> Sample {
    let options = NSWorkspace.OpenConfiguration()
    options.activates = false
    options.hides = true
    options.hidesOthers = false
    options.addsToRecentItems = false
    options.promptsUserIfNeeded = false
    options.createsNewApplicationInstance = true
    options.allowsRunningApplicationSubstitution = false
    // Volatile NSArgumentDomain overrides. Do not load saved volume locations,
    // restore old windows or change the user's extension selection.
    options.arguments = ["-volumeFolders", "()", "-enabledExtensions", "none",
                         "-ApplePersistenceIgnoreState", "YES"]
    let reply = Reply()
    let prior = try preflight(targets)
    let requested = UInt64(Date().timeIntervalSince1970 * 1_000_000)
    let start = now()
    NSWorkspace.shared.openApplication(at: target.directory, configuration: options) { app, _ in
        reply.finish(app)
    }
    while try reply.poll() == nil, now() - start < 15 { pump() }
    guard let app = try reply.poll() else {
        throw ProbeError("Launch timed out. Check for a late hidden launch. No quit request sent.")
    }
    let pid = app.processIdentifier
    guard pid > 1, !prior.contains(pid) else { throw ProbeError("No new PID. No quit request sent.") }
    let initial = try Reading(app, pid: pid, target: target)
    guard initial.birth >= requested else { throw ProbeError("Process predates launch. No quit request sent.") }

    func ownedReading() throws -> Reading {
        let reading = try Reading(app, pid: pid, target: target)
        guard reading.birth == initial.birth else { throw ProbeError("Process identity changed. No quit request sent.") }
        return reading
    }

    func waitHidden(until deadline: Double) throws {
        repeat {
            guard !app.isTerminated, app.isHidden, !app.isActive else {
                throw ProbeError("The probe application did not stay hidden and inactive.")
            }
            if now() >= deadline { return }
            pump(0.02)
        } while true
    }

    let result = Result {
        while !app.isFinishedLaunching {
            guard !app.isTerminated, !app.isActive, now() - start < 15 else {
                throw ProbeError("Hidden startup timed out or the application became active.")
            }
            pump()
        }
        let finished = now()
        let startup = try ownedReading()
        // The LaunchServices hidden-state update can follow didFinishLaunching.
        while !app.isHidden, !app.isActive, !app.isTerminated, now() - finished < 0.25 { pump() }
        try waitHidden(until: now() + 1)
        let before = try ownedReading()
        let idleStart = now()
        try waitHidden(until: idleStart + 1)
        let after = try ownedReading()
        guard after.cpu >= before.cpu, after.rss > 0 else { throw ProbeError("Invalid process counters.") }
        return Sample(round: round, engine: target.engine, startup_ms: milliseconds(finished - start),
                      startup_cpu_ms: milliseconds(startup.cpu), idle_window_ms: milliseconds(now() - idleStart),
                      idle_cpu_ms: milliseconds(after.cpu - before.cpu), idle_rss_bytes: after.rss)
    }

    // Also clean up failed measurements, but only after rechecking identity.
    if !app.isTerminated {
        _ = try ownedReading()
        guard app.terminate() || app.isTerminated else { throw ProbeError("Normal quit was declined. Stopping.") }
        let deadline = now() + 8
        while !app.isTerminated, now() < deadline { pump(0.02) }
        guard app.isTerminated else { throw ProbeError("Timed out waiting for normal quit. Stopping.") }
    }
    return try result.get()
}

func run() throws -> Report {
    let usage = ProbeError("Usage: xcrun swift bench/gui/probe.swift --run [--rounds 6] [--developer-id]")
    var args = CommandLine.arguments.dropFirst().makeIterator()
    guard args.next() == "--run" else { throw usage }
    var rounds = 6
    var developerID = false
    while let flag = args.next() {
        switch flag {
        case "--rounds":
            guard let text = args.next(), let count = Int(text), count > 0 else { throw usage }
            rounds = count
        case "--developer-id": developerID = true
        default: throw usage
        }
    }
    guard geteuid() != 0, ProcessInfo.processInfo.environment["APP_SANDBOX_CONTAINER_ID"] == nil else {
        throw ProbeError("Use a regular unsandboxed user session so launch argument overrides are honored.")
    }
    let build = URL(fileURLWithPath: developerID ? ".build/developer-id" : ".build", isDirectory: true)
        .resolvingSymlinksInPath()
    let targets = try ["blood", "rust"].map { try Target($0, in: build) }
    var sizes: [String: [String: Int]] = [:]
    for target in targets { sizes[target.engine] = try target.sizes() }
    var samples: [Sample] = []
    for round in 1...rounds {
        let order = round.isMultiple(of: 2) ? Array(targets.reversed()) : targets
        for target in order { samples.append(try sample(target, round: round, targets: targets)) }
    }
    return Report(rounds: rounds, sizes: sizes, samples: samples)
}

do {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let report = try run()
    FileHandle.standardOutput.write(try encoder.encode(report) + Data([10]))
} catch {
    let message = (error as? ProbeError)?.message ?? "Could not inspect the local builds or encode the report."
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(1)
}
#else
#error("The SmartDisk GUI probe requires macOS.")
#endif
