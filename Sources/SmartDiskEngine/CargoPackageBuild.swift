import CryptoKit
import Darwin
import Foundation

struct PackageFailure: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

/// A narrow opt-in for one debug binary. The public target and that package's
/// unit directory share native APFS. Cargo owns all compiler output, so no
/// wrapper, second publication or output parser runs on the build path.
public struct CargoPackageBuild: Sendable {
    let cargo: String
    let rustc: String
    let package: String
    let binary: String
    let nativeIncremental: Bool

    static let usage = "Use the installed Cargo 1.100.0 bin/cargo with build or rustc, then --offline --locked --package NAME --bin NAME --jobs 4."

    public init(command: [String]) throws {
        let invalid = PackageFailure(Self.usage)
        guard command.count >= 10, command[0].hasPrefix("/"), command[0].hasSuffix("/bin/cargo"),
              command[1] == "build" || command[1] == "rustc" else { throw invalid }
        nativeIncremental = command[1] == "rustc"
        var flags: Set<String> = []
        var values: [String: String] = [:]
        var it = command.dropFirst(2).makeIterator()
        while let key = it.next() {
            guard flags.insert(key).inserted else { throw invalid }
            switch key {
            case "--offline", "--locked", "--message-format=json": break
            case "--package", "--bin", "--jobs":
                guard let value = it.next() else { throw invalid }
                values[key] = value
            default: throw invalid
            }
        }
        guard flags.contains("--offline"), flags.contains("--locked"),
              let name = values["--package"], Self.validName(name),
              let executable = values["--bin"], Self.validName(executable),
              let jobs = values["--jobs"], jobs.count == 1, ("1"..."8").contains(jobs),
              jobs.utf8.count == 1 else { throw invalid }
        cargo = command[0]
        rustc = String(command[0].dropLast(5)) + "rustc"
        package = name
        binary = executable
    }

    public static func validName(_ s: String) -> Bool {
        guard !s.isEmpty, s.utf8.count <= 128 else { return false }
        for (i, byte) in s.utf8.enumerated() {
            switch byte {
            case 65...90, 97...122, 95: continue
            case 45, 48...57: if i == 0 { return false }
            default: return false
            }
        }
        return true
    }

    /// The cache is tied to one specific Cargo layout. Fetch versions once
    /// before creating anything. Later invocations compare tool file identities.
    func checkVersion() throws {
        for (path, name) in [(cargo, "cargo"), (rustc, "rustc")] {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: path)
            process.arguments = ["--version"]
            let pipe = Pipe()
            process.standardOutput = pipe
            process.standardInput = FileHandle.nullDevice
            try process.run()
            let version = String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            process.waitUntilExit()
            guard process.terminationStatus == 0, version.split(whereSeparator: \.isWhitespace).prefix(2)
                    .elementsEqual([Substring(name), "1.100.0"]) else {
                throw PackageFailure("Package placement needs Cargo and rustc 1.100.0 together. Use --rust-caches build with another toolchain.")
            }
        }
    }

    func settings(project: String, environment env: [String: String]) throws -> [String: String] {
        if nativeIncremental, let value = env["CARGO_INCREMENTAL"], value != "1" {
            throw PackageFailure("Unset CARGO_INCREMENTAL or use 1 for a native incremental cache.")
        }
        let conflicts = ["CARGO_BUILD_TARGET", "CARGO_BUILD_TARGET_DIR", "CARGO_BUILD_BUILD_DIR",
                         "CARGO_TARGET_DIR", "CARGO_BUILD_RUSTC", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS",
                         "CARGO_BUILD_RUSTFLAGS", "CARGO_BUILD_ARTIFACT_DIR", "CARGO_BUILD_DEP_INFO_BASEDIR"]
        for (key, value) in env where !value.isEmpty {
            if conflicts.contains(key) || key.hasPrefix("CARGO_PROFILE_") ||
                (key.hasPrefix("CARGO_TARGET_") && key.hasSuffix("_RUSTFLAGS")) ||
                (key.contains("RUSTC") && key.hasSuffix("_WRAPPER")) ||
                (key == "RUSTC" && value != rustc) {
                throw PackageFailure("Unset \(key) for this package build.")
            }
        }
        let home = env["CARGO_HOME"] ?? (env["HOME"] ?? NSHomeDirectory()) + "/.cargo"
        guard home.hasPrefix("/") else { throw PackageFailure("Use an absolute Cargo home.") }
        var folders = Set([home])
        var folder = project
        while true {
            folders.insert((folder == "/" ? "" : folder) + "/.cargo")
            if folder == "/" { break }
            folder = (folder as NSString).deletingLastPathComponent
        }
        var result = ["home": home, "incremental": env["CARGO_INCREMENTAL"] ?? ""]
        for path in folders {
            for file in ["config", "config.toml"] {
                let candidate = path + "/" + file
                guard let item = try PackageFiles.info(candidate, optional: true) else { continue }
                guard item.st_mode & S_IFMT == S_IFREG, item.st_size <= 1024 * 1024 else {
                    throw PackageFailure("Expected a regular Cargo config of at most 1 MiB.")
                }
                let bytes = try Data(contentsOf: URL(fileURLWithPath: candidate))
                // Conservative preflight for trusted workspaces. Leave unknown
                // layouts to Cargo's ordinary paths, never migrate a cache.
                let text = String(decoding: bytes, as: UTF8.self).lowercased()
                    .replacingOccurrences(of: "_", with: "-")
                for line in text.split(whereSeparator: \.isNewline) {
                    let source = line.prefix { $0 != "#" }
                    let compact = source.filter { !$0.isWhitespace && $0 != "\"" && $0 != "'" }
                    if ["wrapper", "include", "target-dir", "build-dir", "artifact-dir", "target="].contains(where: { compact.contains($0) }) {
                        throw PackageFailure("Choose a Cargo configuration without wrappers, includes, target triples or output overrides.")
                    }
                }
                result[candidate] = Data(SHA256.hash(data: bytes)).base64EncodedString()
            }
        }
        return result
    }

    public func withCache(directory: String, project: String, mount: String,
                          launch: ([String: String], String?) throws -> Int32) throws -> Int32 {
        let env = ProcessInfo.processInfo.environment
        let config = try settings(project: project, environment: env)
        let cache = try PackageFiles(build: self, directory: directory, project: project, mount: mount,
                                     home: env["HOME"] ?? NSHomeDirectory())
        return try cache.withLock(settings: config) {
            var child = ["CARGO_TARGET_DIR": cache.target, "CARGO_BUILD_BUILD_DIR": cache.intermediates,
                         "RUSTC": rustc]
            let lib = String(cargo.dropLast("bin/cargo".count)) + "lib"
            if access(lib + "/libLLVM.dylib", R_OK) == 0 { child["DYLD_FALLBACK_LIBRARY_PATH"] = lib }
            // Only the final binary receives this path via cargo rustc.
            // Setting RUSTFLAGS would also move dependency builds.
            return try launch(child, nativeIncremental ? cache.incremental : nil)
        }
    }
}
