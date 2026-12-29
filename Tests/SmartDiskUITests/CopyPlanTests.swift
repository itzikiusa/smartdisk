import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest
@testable import SmartDisk

final class CopyPlanTests: XCTestCase, @unchecked Sendable {
    let general = StoragePolicy(extensionID: "builds", codec: .lzbitmap, blockBytes: 65536)
    let scoped = StoragePolicy(extensionID: "development", codec: .lz4, blockBytes: 4096)

    private func temporaryFolder() throws -> URL {
        let parent = try CopyClient.physicalDirectory(FileManager.default.temporaryDirectory)
        let root = parent.appendingPathComponent("smartdisk-ui-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        return root
    }

    private func example(_ source: URL) -> StorageRules {
        StorageRules(rules: [
            StorageRule(folder: nil, patterns: ["rlib"], policy: general),
            StorageRule(folder: source.appendingPathComponent("hot").path, patterns: ["*"], policy: scoped),
            StorageRule(folder: source.appendingPathComponent("hot/private").path, patterns: ["rlib"], policy: nil),
            StorageRule(folder: nil, patterns: ["mp4"], policy: nil),
        ])
    }

    @MainActor
    func testSettingsPersistAndInvalidRulesCannotSilentlyEnableFiles() throws {
        let domain = "com.itzikiusa.test.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let root = try temporaryFolder()
        defer { try? FileManager.default.removeItem(at: root) }
        let rules = example(root)
        let library = RuleLibrary(defaults: defaults)
        XCTAssertEqual(library.current, StorageRules())
        try library.replace(with: rules)
        let next = RuleLibrary(defaults: defaults)
        XCTAssertEqual(next.current, try rules.validated())
        let output = root.appendingPathComponent("rules.json")
        try next.export(to: output)
        XCTAssertEqual(try StorageRules.readDocument(at: output), next.current)
        XCTAssertThrowsError(try next.export(to: output))
        let invalid = StorageRules(rules: rules.rules + [rules.rules[0]])
        XCTAssertThrowsError(try next.replace(with: invalid))
        XCTAssertEqual(RuleLibrary(defaults: defaults).current, next.current)
        let corrupt = Data("{".utf8)
        defaults.set(corrupt, forKey: RuleLibrary.key)
        let restored = RuleLibrary(defaults: defaults)
        XCTAssertNil(restored.current)
        XCTAssertNotNil(restored.failure)
        let rescue = root.appendingPathComponent("rescued.json")
        try restored.export(to: rescue)
        XCTAssertEqual(try Data(contentsOf: rescue), corrupt)
        try restored.replace(with: StorageRules.readDocument(at: output))
        XCTAssertEqual(restored.current, next.current)
        XCTAssertNil(restored.failure)
    }

    func testSelectionCanOmitFilesAndCountsEachInclusionOnlyOnce() {
        let files = [1, 2, 3].map {
            InspectedFile(relativePath: "\($0).rlib", policy: general, logicalBytes: Int64($0), sha256: Data())
        }
        var plan = CopySelection(CopyGroup(source: URL(fileURLWithPath: "/example"), policy: general, files: files))
        XCTAssertEqual(plan.count, 3)
        XCTAssertEqual(plan.bytes, 6)
        plan.set(1, selected: false)
        plan.set(1, selected: false)
        XCTAssertEqual(plan.selected, [files[0], files[2]])
        XCTAssertEqual(plan.bytes, 4)
        plan.set(Array(files.indices), selected: false)
        XCTAssertEqual(plan.count, 0)
        XCTAssertEqual(plan.bytes, 0)
        plan.set([0, 2], selected: true)
        XCTAssertEqual(plan.selected, [files[0], files[2]])
        plan.set(Array(files.indices), selected: true)
        XCTAssertEqual(plan.selected, files)
        XCTAssertEqual(plan.bytes, 6)
    }

    @MainActor
    func testSettingsChangeInvalidatesStalePreview() throws {
        let folder = try temporaryFolder()
        defer { try? FileManager.default.removeItem(at: folder) }
        let session = PreviewSession()
        session.folder = folder
        let first = session.revision
        session.report = try Inspector().inspect(folder, enabled: ["development"])
        session.clear()
        XCTAssertNotEqual(session.revision, first)
        XCTAssertNil(session.report)
        XCTAssertEqual(session.folder, folder)
    }

    func testRejectsSymlinkRootAndDatabaseSidecars() throws {
        let root = try temporaryFolder()
        defer { try? FileManager.default.removeItem(at: root) }
        let destination = root.appendingPathComponent("out")
        let source = root.appendingPathComponent("source")
        for url in [source, destination] {
            try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
        }
        let link = root.appendingPathComponent("link")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: source)
        XCTAssertThrowsError(try CopyClient.physicalDirectory(link))
        let fd = open(destination.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC)
        guard fd >= 0 else { throw POSIXError(.EIO) }
        defer { close(fd) }
        for suffix in ["-wal", "-shm", "-journal"] {
            let name = "db\(suffix).sqlite"
            try Data([1]).write(to: source.appendingPathComponent(name))
            let report = try Inspector().inspect(source, enabled: ["databases"], collectManifest: true)
            let file = try XCTUnwrap(report.manifest.first { $0.relativePath == name })
            try Data([2]).write(to: source.appendingPathComponent(name + suffix))
            XCTAssertThrowsError(try VerifiedCopy.copy(from: source, files: [file], toDirectoryFD: fd, name: name))
            XCTAssertFalse(FileManager.default.fileExists(atPath: destination.appendingPathComponent(name).path))
        }
    }

    func testReportedMountMustUseExactSettings() throws {
        let valid: [String: Any] = [
            "path": "/store", "id": "builds", "mounted": true, "mountpoint": "/store/Volume",
            "capacity_bytes": 1 << 30, "physical_bytes": 1024, "block_bytes": 65536,
            "codec": "lzbitmap", "shared_blocks": true
        ]
        func state(_ dictionary: [String: Any]) throws -> VolumeStatus {
            try JSONDecoder().decode(VolumeStatus.self, from: JSONSerialization.data(withJSONObject: dictionary))
        }
        XCTAssertTrue(try state(valid).accepts(general))
        let invalid: [String: Any] = ["id": "development", "mounted": false, "codec": "lz4",
            "shared_blocks": false, "storage_error": "failed", "block_bytes": 16384,
            "cleanup_pending": true, "verification_required": true]
        for (key, value) in invalid {
            var copy = valid
            copy[key] = value
            XCTAssertFalse(try state(copy).accepts(general), key)
        }
    }

    /// Runs under scripts/check.sh --mounted against the packaged helper.
    /// Do not delete a scratch tree after a failed mount or verify.
    func testMountedRuleCopy() async throws {
        guard let path = ProcessInfo.processInfo.environment["SMARTDISK_TEST_COPY_TOOL"], !path.isEmpty else {
            throw XCTSkip("Use scripts/check.sh --mounted for real volumes.")
        }
        let helper = VolumeClient(executable: URL(fileURLWithPath: path))
        let client = CopyClient(helper: helper)
        let manager = FileManager.default
        let root = try temporaryFolder()
        let source = root.appendingPathComponent("Originals", isDirectory: true)
        let content: [String: Data] = [
            "lib.rlib": Data(repeating: 12, count: 131079),
            "skip.rlib": Data(repeating: 2, count: 17),
            "hot/lib.rlib": Data((0..<74003).map { UInt8(truncatingIfNeeded: $0) }),
            "hot/empty": Data(),
            "hot/private/hidden.rlib": Data([3]),
            "video.mp4": Data([4]),
        ]
        for (name, data) in content {
            let url = source.appendingPathComponent(name)
            try manager.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try data.write(to: url)
        }
        let rules = try StorageRules(document: example(source).document())
        let report = try Inspector(rules: rules).inspect(source, enabled: ["development", "builds"], collectManifest: true)
        XCTAssertEqual(report.manifest.map(\.relativePath).sorted(), ["hot/empty", "hot/lib.rlib", "lib.rlib", "skip.rlib"])
        for policy in [general, scoped] {
            let store = root.appendingPathComponent("My \(policy.extensionID)", isDirectory: true)
            let group = CopyGroup(source: source, policy: policy, files: report.manifest.filter { $0.policy == policy })
            var selection = CopySelection(group)
            if let skip = group.files.firstIndex(where: { $0.relativePath == "skip.rlib" }) { selection.set(skip, selected: false) }
            let files = selection.selected
            XCTAssertEqual(files.count, policy == general ? 1 : 2)
            let created = try await helper.run(.create(extensionID: policy.extensionID, gib: 2, codec: policy.codec,
                                                        blockKiB: policy.blockBytes / 1024), in: store)
            XCTAssertTrue(created.canMount)
            func refuse(_ entries: [InspectedFile], name: String) async {
                do {
                    _ = try await client.copy(from: source, files: entries, to: store, name: name)
                    XCTFail("An unsafe copy was accepted")
                } catch {
                    XCTAssertFalse(manager.fileExists(atPath: store.appendingPathComponent("Volume/" + name).path))
                }
            }
            await refuse(files, name: "Offline")
            do {
                _ = try await client.compare(files: files, in: store, name: "Verified")
                XCTFail("Comparison fell through to an offline folder")
            } catch {
                XCTAssertFalse(manager.fileExists(atPath: store.appendingPathComponent("Volume/Verified").path))
            }
            do {
                let mounted = try await helper.run(.mount, in: store)
                XCTAssertTrue(mounted.accepts(policy))
                await refuse(report.manifest.filter { $0.policy != policy }, name: "Wrong settings")
                let output = try await client.copy(from: source, files: files, to: store, name: "Verified")
                do {
                    _ = try await client.copy(from: source, files: files, to: store, name: "Verified")
                    XCTFail("Copy replaced an existing directory")
                } catch { XCTAssertTrue(manager.fileExists(atPath: output.path)) }
                if policy == general {
                    let changed = source.appendingPathComponent("lib.rlib")
                    let original = try XCTUnwrap(content["lib.rlib"])
                    try Data(repeating: 55, count: original.count).write(to: changed)
                    await refuse(files, name: "Stale")
                    try original.write(to: changed)
                }
                _ = try await helper.run(.eject, in: store)
                let verified = try await helper.run(.verify, in: store)
                XCTAssertTrue(verified.canMount)
                _ = try await helper.run(.mount, in: store)
                let compared = try await client.compare(files: files, in: store, name: "Verified")
                XCTAssertEqual(compared.path, output.path)
                do {
                    _ = try await client.compare(files: report.manifest.filter { $0.policy != policy },
                                                 in: store, name: "Verified")
                    XCTFail("Comparison accepted the wrong volume policy")
                } catch { XCTAssertTrue(manager.fileExists(atPath: output.path)) }
                for (name, original) in content {
                    XCTAssertEqual(try Data(contentsOf: source.appendingPathComponent(name)), original)
                    let copy = output.appendingPathComponent(name)
                    if files.contains(where: { $0.relativePath == name }) {
                        XCTAssertEqual(try Data(contentsOf: copy), original)
                    } else {
                        XCTAssertFalse(manager.fileExists(atPath: copy.path))
                    }
                }
                _ = try await helper.run(.eject, in: store)
                let final = try await helper.run(.verify, in: store)
                guard final.canMount else { throw VolumeError(message: "Failed to confirm ejection and verification.") }
            } catch {
                if let state = try? await helper.run(.status, in: store), state.needsEject {
                    _ = try? await helper.run(.eject, in: store)
                }
                print("Preserved copy test folder \(root.path)")
                throw error
            }
        }
        try manager.removeItem(at: root)
        print("Verified two mounted storage policies and three selected files after remount.")
    }

}
