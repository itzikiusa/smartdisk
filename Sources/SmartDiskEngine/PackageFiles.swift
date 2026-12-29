import CryptoKit
import Darwin
import Foundation

/// Never adopt existing build output. A session has two private roots and
/// exactly one managed directory symlink. Only the random pairing token and
/// the native receipt are SmartDisk's. Cargo manages its own files.
struct PackageFiles {
    let build: CargoPackageBuild
    let project, mount, native, root: String
    let host, volume: dev_t
    var target: String { native + "/target" }
    var package: String { native + "/package" }
    var incremental: String { native + "/incremental" }
    var intermediates: String { root + "/intermediates" }
    var units: String { intermediates + "/debug/build" }
    var link: String { units + "/" + build.package }
    var nativeDirs: [String] {
        [native, package, target, target + "/debug"] + (build.nativeIncremental ? [incremental] : [])
    }
    var mountDirs: [String] { [root, intermediates, intermediates + "/debug", units] }
    static let changed = PackageFailure("The package cache is incomplete or changed. Keep both locations and choose a fresh native directory.")
    static let invalid = PackageFailure("Choose a new native directory outside the checkout and volume folder, with a user-owned parent on the host drive.")

    static func info(_ path: String, optional: Bool = false) throws -> stat? {
        var item = stat()
        if lstat(path, &item) == 0 { return item }
        if optional && errno == ENOENT { return nil }
        throw changed
    }

    private static func canonical(_ path: String) -> Bool {
        guard let actual = realpath(path, nil) else { return false }
        defer { free(actual) }
        return path.utf8.elementsEqual(String(cString: actual).utf8)
    }

    private static func key(_ elements: [String]) -> String {
        SHA256.hash(data: Data(elements.joined(separator: "\0").utf8)).prefix(16)
            .map { String(format: "%02x", $0) }.joined()
    }

    init(build: CargoPackageBuild, directory: String, project: String, mount: String, home: String) throws {
        self.build = build
        self.project = project
        self.mount = mount
        let store = (mount as NSString).deletingLastPathComponent
        // Preserve the original key for build. Switching to rustc creates
        // a separate pair and cannot silently adopt a previous cache.
        let identity = [mount, project, build.package, build.binary, build.cargo]
            + (build.nativeIncremental ? ["native-incremental"] : [])
        native = directory == "auto" ? home + "/Library/Caches/SmartDisk-" + Self.key(identity) : directory
        root = mount + "/.smartdisk-package-" + Self.key(identity + [native])
        let parent = (native as NSString).deletingLastPathComponent
        let leaf = (native as NSString).lastPathComponent
        guard native.hasPrefix("/"), native == parent + "/" + leaf, leaf != ".", leaf != "..",
              !native.utf8.contains(0), !native.contains(","), !native.hasPrefix(project + "/"),
              !native.hasPrefix(store + "/"), native != project, native != store,
              Self.canonical(mount), Self.canonical(parent), Self.canonical(project),
              let base = try Self.info(parent), let backing = try Self.info(store), let disk = try Self.info(mount),
              base.st_mode & S_IFMT == S_IFDIR, base.st_uid == geteuid(), base.st_mode & 0o022 == 0,
              base.st_dev == backing.st_dev, disk.st_dev != backing.st_dev else { throw Self.invalid }
        host = base.st_dev
        volume = disk.st_dev
        for name in ["Cargo.toml", "Cargo.lock"] {
            guard let item = try Self.info(project + "/" + name), item.st_mode & S_IFMT == S_IFREG else {
                throw PackageFailure("Run from the root of a locked Cargo workspace.")
            }
        }
    }

    private func tools() throws -> [String] {
        try [build.cargo, build.rustc].map { file in
            guard Self.canonical(file), let s = try Self.info(file), s.st_mode & S_IFMT == S_IFREG,
                  s.st_nlink == 1, s.st_mode & 0o7022 == 0, access(file, X_OK) == 0 else {
                throw PackageFailure(CargoPackageBuild.usage)
            }
            return "\(file)\0\(s.st_dev):\(s.st_ino):\(s.st_size):\(s.st_ctimespec.tv_sec):\(s.st_ctimespec.tv_nsec)"
        }
    }

    private func privateDirectory(_ path: String, on device: dev_t) throws -> UInt64 {
        guard let item = try Self.info(path), item.st_mode & S_IFMT == S_IFDIR, item.st_uid == geteuid(),
              item.st_mode & 0o777 == 0o700, item.st_dev == device else { throw Self.changed }
        return item.st_ino
    }

    private struct Receipt: Codable, Equatable {
        let schema: Int
        let token: Data
        let paths: [String]
        let inodes: [UInt64]
        let tools: [String]
        let settings: [String: String]
        var output: PackageOutput?
    }

    private func receipt(settings: [String: String]) throws -> Receipt {
        let fm = FileManager.default
        guard let cwd = try Self.info(project),
              let symlink = try Self.info(link), symlink.st_mode & S_IFMT == S_IFLNK,
              symlink.st_uid == geteuid(), symlink.st_dev == volume, symlink.st_nlink == 1,
              try fm.destinationOfSymbolicLink(atPath: link) == package else { throw Self.changed }
        let local = try nativeDirs.map { try privateDirectory($0, on: host) }
        let mounted = try mountDirs.map { try privateDirectory($0, on: volume) }
        if build.nativeIncremental {
            for child in try fm.contentsOfDirectory(atPath: incremental) {
                guard let item = try Self.info(incremental + "/" + child),
                      item.st_uid == geteuid(), item.st_dev == host,
                      item.st_mode & S_IFMT == S_IFDIR else { throw Self.changed }
            }
        }
        for child in try fm.contentsOfDirectory(atPath: units) where child != build.package {
            guard let item = try Self.info(units + "/" + child),
                  item.st_dev == volume, item.st_mode & S_IFMT != S_IFLNK else { throw Self.changed }
        }
        let output = try checkOutputs()
        let file = try openPrivate(root + "/id", device: volume, create: false)
        defer { try? file.close() }
        guard let id = try file.readToEnd(), id.count == 36 else { throw Self.changed }
        return Receipt(schema: 1, token: id, paths: [project, native, root, build.package, build.binary],
                       inodes: [cwd.st_ino, symlink.st_ino] + local + mounted,
                       tools: try tools(), settings: settings, output: output)
    }

    /// A failed compile can leave the previous public executable and remove
    /// the internal unit. Neither may redirect the next build to another path.
    private func checkOutputs() throws -> PackageOutput? {
        func binary(_ path: String) throws -> stat? {
            guard let s = try Self.info(path, optional: true) else { return nil }
            guard s.st_dev == host, s.st_uid == geteuid(), s.st_mode & S_IFMT == S_IFREG,
                  s.st_mode & 0o7022 == 0, s.st_size > 0, access(path, X_OK) == 0 else { throw Self.changed }
            return s
        }
        let result = try binary(target + "/debug/" + build.binary)
        if let deps = try Self.info(target + "/debug/" + build.binary + ".d", optional: true) {
            guard deps.st_dev == host, deps.st_uid == geteuid(), deps.st_nlink == 1,
                  deps.st_mode & S_IFMT == S_IFREG else { throw Self.changed }
        }
        var unit: stat?
        var unitPath: String?
        for name in try FileManager.default.contentsOfDirectory(atPath: package) {
            let path = package + "/" + name
            guard name.count == 16, name.allSatisfy(\.isHexDigit),
                  let folder = try Self.info(path), folder.st_mode & S_IFMT == S_IFDIR,
                  folder.st_dev == host else { throw Self.changed }
            guard let out = try Self.info(path + "/out", optional: true) else { continue }
            guard out.st_mode & S_IFMT == S_IFDIR, out.st_dev == host else { throw Self.changed }
            let executable = build.binary.replacingOccurrences(of: "-", with: "_")
            if let found = try binary(path + "/out/" + executable) {
                guard unit == nil else { throw Self.changed }
                unit = found
                unitPath = path + "/out/" + executable
            }
        }
        if let unit, let result, unit.st_ino == result.st_ino {
            guard result.st_nlink == 2 else { throw Self.changed }
        } else {
            guard (unit?.st_nlink ?? 1) == 1, (result?.st_nlink ?? 1) == 1 else { throw Self.changed }
        }
        guard let result else {
            guard unit == nil else { throw Self.changed }
            return nil
        }
        return PackageOutput(target: .init(result), unit: unit.map(PackageOutput.Stamp.init), unitPath: unitPath)
    }

    private func openPrivate(_ path: String, device: dev_t, create: Bool, update: Bool = false) throws -> FileHandle {
        let flags = O_CLOEXEC | O_NOFOLLOW_ANY | O_NONBLOCK | (create || update ? O_RDWR : O_RDONLY)
            | (create ? O_CREAT | O_EXCL : 0)
        let fd = open(path, flags, 0o600)
        var item = stat()
        guard fd >= 0, fstat(fd, &item) == 0, item.st_mode & S_IFMT == S_IFREG, item.st_dev == device,
              item.st_nlink == 1, item.st_mode & 0o777 == 0o600, item.st_uid == geteuid(),
              item.st_size <= 65536 else {
            if fd >= 0 { close(fd) }
            throw Self.changed
        }
        return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }

    func withLock(settings: [String: String], launch: () throws -> Int32) throws -> Int32 {
        let create = try Self.info(native, optional: true) == nil
        if create {
            guard try Self.info(root, optional: true) == nil else { throw Self.changed }
            let before = try tools()
            try build.checkVersion()
            guard try tools() == before else { throw Self.changed }
            for path in nativeDirs + mountDirs {
                guard mkdir(path, 0o700) == 0 else { throw Self.changed }
            }
            let token = try openPrivate(root + "/id", device: volume, create: true)
            try token.write(contentsOf: Data(UUID().uuidString.utf8))
            try token.synchronize()
            try token.close()
            guard symlink(package, link) == 0 else { throw Self.changed }
        }
        _ = try privateDirectory(native, on: host)
        let marker = try openPrivate(native + "/session.json", device: host, create: create, update: true)
        defer { try? marker.close() }
        let fd = marker.fileDescriptor
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw PackageFailure("This package cache is already in use.") }
        func save(_ receipt: Receipt) throws {
            let data = try JSONEncoder().encode(receipt)
            guard data.count <= 65536 else { throw Self.changed }
            try marker.seek(toOffset: 0)
            try marker.truncate(atOffset: 0)
            try marker.write(contentsOf: data)
            try marker.synchronize()
        }
        var expected = try receipt(settings: settings)
        if create {
            guard expected.output == nil else { throw Self.changed }
            try save(expected)
        } else {
            guard let data = try marker.readToEnd(),
                  try JSONDecoder().decode(Receipt.self, from: data) == expected else { throw Self.changed }
        }
        // Keep the receipt close-on-exec. Only the parent modifies it.
        let status = try launch()
        let after = try receipt(settings: settings)
        let previous = expected.output
        expected.output = after.output
        guard expected == after else { throw Self.changed }
        if status == 0 {
            guard let output = after.output else { throw Self.changed }
            if build.nativeIncremental, try FileManager.default.contentsOfDirectory(atPath: incremental).isEmpty {
                throw PackageFailure("Cargo did not create the selected binary’s incremental cache.")
            }
            try output.verify(publicPath: target + "/debug/" + build.binary)
            guard try checkOutputs() == output else { throw Self.changed }
        } else if let previous {
            guard let next = after.output, previous.target == next.target,
                  next.unit == nil || previous == next else { throw Self.changed }
        } else if after.output != nil {
            throw Self.changed
        }
        if previous != after.output { try save(after) }
        return status
    }
}
