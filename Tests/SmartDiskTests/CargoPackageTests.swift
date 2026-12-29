import Foundation
@testable import SmartDiskEngine
import XCTest

final class CargoPackageTests: XCTestCase {
    let command = ["/opt/toolchain/bin/cargo", "build", "--offline", "--locked",
                   "--package", "example-lib", "--bin", "example_tool", "--jobs", "4"]

    func testOnlyBuildVolumesAcceptDedicatedPackageRoots() throws {
        for folder in ["auto", "/Users/person/Private build folder"] {
            let flags = ["--rust-package-dir", folder]
            let plan = try BuildCaches(flags[...])
            XCTAssertEqual(plan.language, "rust")
            XCTAssertEqual(plan.packageDirectory, folder)
            for profile in ["rust", "builds"] {
                XCTAssertEqual(try plan.directories(profile: profile, project: "/repo"), [:])
            }
            for profile in ["go", "development", "databases", "unknown"] {
                XCTAssertThrowsError(try plan.directories(profile: profile, project: "/repo"))
            }
        }
        for folder in ["", "relative", "both", "AUTO", "../parent"] {
            XCTAssertThrowsError(try BuildCaches(["--rust-package-dir", folder]))
        }
        XCTAssertNil(try BuildCaches(["--rust-caches", "both"]).packageDirectory)
    }

    func testOnlyExplicitOfflineLockedDebugBuilds() throws {
        let direct = try CargoPackageBuild(command: command)
        XCTAssertEqual(direct.cargo, command[0])
        XCTAssertEqual(direct.rustc, "/opt/toolchain/bin/rustc")
        XCTAssertEqual(direct.package, "example-lib")
        XCTAssertEqual(direct.binary, "example_tool")
        XCTAssertNoThrow(try CargoPackageBuild(command: command + ["--message-format=json"]))
        let shuffled = [command[0], "build", "--bin", "demo", "--offline", "--jobs", "2",
                        "--locked", "--package", "foo-bar"]
        XCTAssertNoThrow(try CargoPackageBuild(command: shuffled))
        for n in command.indices {
            var missing = command
            missing.remove(at: n)
            XCTAssertThrowsError(try CargoPackageBuild(command: missing))
        }
        for extra in [["--release"], ["--config", "build.jobs=1"], ["--offline"], ["--locked"],
                      ["--target-dir", "elsewhere"], ["--package", "another"], ["--jobs", "4"],
                      ["--bin", "another"], ["--message-format=json", "--message-format=json"]] {
            XCTAssertThrowsError(try CargoPackageBuild(command: command + extra))
        }
    }

    func testOnlyPlainNamesAndKnownJobCount() {
        for (index, invalid) in [(0, ["cargo", "./bin/cargo", "/tmp/other"]), (1, ["clean", "test", "run"]),
                                 (5, ["", "1foo", "foo/../bar", "foo.bar", "-x", "ä", "*", "a:b", "foo bar"]),
                                 (7, [".", "..", "π", "x\0y", "-h", "y/z", String(repeating: "x", count: 129)]),
                                 (9, ["0", "9", "3.0", "-1", "10", "1 ", "+1", "５"])] {
            for value in invalid {
                var bad = command
                bad[index] = value
                XCTAssertThrowsError(try CargoPackageBuild(command: bad))
            }
        }
    }

    func testNativeIncrementalIsOptInAndNeverAcceptsFreeFormCompilerOptions() throws {
        let normal = try CargoPackageBuild(command: command)
        XCTAssertFalse(normal.nativeIncremental)
        var args = command
        args[1] = "rustc"
        let active = try CargoPackageBuild(command: args)
        XCTAssertTrue(active.nativeIncremental)
        XCTAssertNoThrow(try CargoPackageBuild(command: args + ["--message-format=json"]))
        for extra in [["--"], ["--", "-Cincremental=/tmp"], ["--", "-C", "incremental=."],
                      ["--lib"], ["--bin", "other"], ["--tests"], ["--release"]] {
            XCTAssertThrowsError(try CargoPackageBuild(command: args + extra))
        }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        for value in ["", "0", "false", "01"] {
            let env = ["HOME": root.path, "CARGO_INCREMENTAL": value]
            XCTAssertThrowsError(try active.settings(project: root.path, environment: env))
            XCTAssertNoThrow(try normal.settings(project: root.path, environment: env))
        }
        for env in [["HOME": root.path], ["HOME": root.path, "CARGO_INCREMENTAL": "1"]] {
            XCTAssertNoThrow(try active.settings(project: root.path, environment: env))
        }
    }

    func testConfigIdentityAndConflictingEnvironment() throws {
        let build = try CargoPackageBuild(command: command)
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let config = root.appendingPathComponent(".cargo")
        try FileManager.default.createDirectory(at: config, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let env = ["HOME": root.path, "CARGO_HOME": config.path, "RUSTC": build.rustc]
        let settings = try build.settings(project: root.path, environment: env)
        for key in ["RUSTFLAGS", "RUSTC", "CARGO_BUILD_RUSTC", "CARGO_TARGET_DIR",
                    "CARGO_BUILD_BUILD_DIR", "RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER",
                    "CARGO_BUILD_RUSTFLAGS", "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS", "CARGO_PROFILE_DEV_DEBUG"] {
            var invalid = env
            invalid[key] = "other"
            XCTAssertThrowsError(try build.settings(project: root.path, environment: invalid))
        }
        let file = config.appendingPathComponent("config.toml")
        try Data("[term]\nverbose=true # include comment\n".utf8).write(to: file)
        XCTAssertNotEqual(settings, try build.settings(project: root.path, environment: env))
        for key in ["target_dir", "build-dir", "include", "rustc-wrapper", "artifact-dir", "target", "build.target"] {
            try Data("[build]\n\(key)=\"other\"\n".utf8).write(to: file)
            XCTAssertThrowsError(try build.settings(project: root.path, environment: env))
        }
    }

    func testPackageVerificationRequiresMatchingContentsAndPinnedIdentities() throws {
        // Foundation can present /private/var as /var even after resolving
        // symlinks. The production O_NOFOLLOW_ANY check requires a real path.
        let parent = try XCTUnwrap(realpath(FileManager.default.temporaryDirectory.path, nil))
        defer { free(parent) }
        let root = URL(fileURLWithPath: String(cString: parent)).appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let unit = root.appendingPathComponent("unit")
        let target = root.appendingPathComponent("target")
        let contents = Data(repeating: 0x23, count: 1024 * 1024 + 12)
        try contents.write(to: unit)

        func output() throws -> PackageOutput {
            let a = try XCTUnwrap(PackageFiles.info(target.path))
            let b = try XCTUnwrap(PackageFiles.info(unit.path))
            return PackageOutput(target: .init(a), unit: .init(b), unitPath: unit.path)
        }
        try contents.write(to: target)
        let prior = try output()
        XCTAssertNoThrow(try prior.verify(publicPath: target.path))
        var different = contents
        different[different.count - 1] = 0x45
        try different.write(to: target)
        XCTAssertThrowsError(try output().verify(publicPath: target.path))
        try FileManager.default.removeItem(at: target)
        try FileManager.default.copyItem(at: unit, to: target)
        XCTAssertThrowsError(try prior.verify(publicPath: target.path))
        XCTAssertNoThrow(try output().verify(publicPath: target.path))
        // A copy-on-write clone can diverge without changing its length or
        // either inode. Even newly sampled stamps must reject the changed file.
        let clone = try output()
        let edit = try FileHandle(forWritingTo: target)
        try edit.seek(toOffset: 4096)
        try edit.write(contentsOf: Data([0x99]))
        try edit.synchronize()
        try edit.close()
        let divergent = try output()
        XCTAssertEqual(divergent.target.inode, clone.target.inode)
        XCTAssertEqual(divergent.target.bytes, clone.target.bytes)
        XCTAssertThrowsError(try divergent.verify(publicPath: target.path))
        XCTAssertEqual(try Data(contentsOf: unit), contents)
        try FileManager.default.removeItem(at: target)
        try FileManager.default.linkItem(at: unit, to: target)
        XCTAssertNoThrow(try output().verify(publicPath: target.path))
        try FileManager.default.removeItem(at: target)
        try FileManager.default.createSymbolicLink(at: target, withDestinationURL: unit)
        let link = try XCTUnwrap(PackageFiles.info(unit.path))
        let forged = PackageOutput(target: .init(link), unit: .init(link), unitPath: unit.path)
        XCTAssertThrowsError(try forged.verify(publicPath: target.path))
    }
}
