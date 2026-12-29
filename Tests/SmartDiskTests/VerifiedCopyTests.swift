import CryptoKit
import Darwin
import Foundation
import SmartDiskEngine
import SmartDiskKit
import Synchronization
import XCTest

final class VerifiedCopyTests: XCTestCase, @unchecked Sendable {
    private let policy = StoragePolicy(extensionID: "development", codec: .lz4, blockBytes: 16384)
    private let bytes = Data("text".utf8)

    private func folder(_ parent: URL, _ name: String) throws -> URL {
        let path = parent.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: path, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        return path
    }

    private func fixture() throws -> (source: URL, destination: URL, fd: Int32) {
        // Use a physical spelling of the temp parent. The API refuses symlinks
        // even in the absolute path to the inspection root.
        let temp = FileManager.default.temporaryDirectory
        let resolved = try XCTUnwrap(realpath(temp.path, nil))
        defer { free(resolved) }
        let base = URL(fileURLWithPath: String(cString: resolved), isDirectory: true)
        let root = try folder(base, "smartdisk-copy-\(UUID().uuidString)")
        addTeardownBlock { try FileManager.default.removeItem(at: root) }
        let src = try folder(root, "source")
        let dst = try folder(root, "destination")
        try bytes.write(to: src.appendingPathComponent("input.rs"))
        let fd = open(dst.path, O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW)
        guard fd >= 0 else { throw POSIXError(.EBADF) }
        addTeardownBlock { close(fd) }
        return (src, dst, fd)
    }

    private func record(_ path: String = "input.rs", data: Data? = nil, use: StoragePolicy? = nil) -> InspectedFile {
        let content = data ?? bytes
        return InspectedFile(relativePath: path, policy: use ?? policy, logicalBytes: Int64(content.count),
                             sha256: Data(SHA256.hash(data: content)))
    }

    private func names(_ root: URL) throws -> [String] {
        try FileManager.default.contentsOfDirectory(atPath: root.path)
    }

    func testPreviewedFilesAreCopiedExactlyWithModeAndTime() throws {
        let (source, destination, fd) = try fixture()
        let src = try folder(source, "資料 א")
        let payload = Data(repeating: 0x62, count: 3 * 256 * 1024 + 13)
        let executable = src.appendingPathComponent("tool.swift")
        try payload.write(to: executable)
        let date = Date(timeIntervalSince1970: 1700000000)
        try FileManager.default.setAttributes([.posixPermissions: 0o750, .modificationDate: date],
                                              ofItemAtPath: executable.path)
        try Data().write(to: source.appendingPathComponent("empty.md"))
        try Data(count: 65536).write(to: source.appendingPathComponent(".hidden.rs"))
        try bytes.write(to: source.appendingPathComponent("unselected.mp4"))
        let files = try Inspector().inspect(source, enabled: ["development"], collectManifest: true).manifest
        XCTAssertEqual(files.count, 4)
        let progress = Mutex<[Int]>([])
        try VerifiedCopy.copy(from: source, files: files, toDirectoryFD: fd, name: "Saved files") { index in
            progress.withLock { $0.append(index) }
        }
        XCTAssertEqual(progress.withLock { $0 }, [1, 2, 3, 4])
        XCTAssertEqual(try names(destination), ["Saved files"])
        let published = destination.appendingPathComponent("Saved files")
        for file in files {
            let from = source.appendingPathComponent(file.relativePath)
            let to = published.appendingPathComponent(file.relativePath)
            XCTAssertEqual(try Data(contentsOf: to), try Data(contentsOf: from))
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: published.appendingPathComponent("unselected.mp4").path))
        let saved = published.appendingPathComponent("資料 א/tool.swift")
        let info = try FileManager.default.attributesOfItem(atPath: saved.path)
        XCTAssertEqual((info[.posixPermissions] as? NSNumber)?.intValue, 0o750)
        XCTAssertEqual(info[.modificationDate] as? Date, date)
        try Data([1]).write(to: saved)
        XCTAssertEqual(try Data(contentsOf: executable), payload)
    }

    func testCompareExistingCopyReadsThePreviewBytesAgainWithoutChangingFiles() throws {
        let (src, dst, fd) = try fixture()
        let sub = try folder(src, "δοκιμή")
        try Data().write(to: sub.appendingPathComponent("a.rs"))
        try Data(repeating: 0x52, count: 820003).write(to: sub.appendingPathComponent("b.rs"))
        let entries = try Inspector().inspect(src, enabled: ["development"], collectManifest: true).manifest
        XCTAssertEqual(entries.count, 3)
        try VerifiedCopy.copy(from: src, files: entries, toDirectoryFD: fd, name: "Verified")
        let progress = Mutex<[Int]>([])
        try VerifiedCopy.compare(files: entries, inDirectoryFD: fd, name: "Verified") { i in
            progress.withLock { $0.append(i) }
        }
        XCTAssertEqual(progress.withLock { $0 }, [1, 2, 3])
        let copy = dst.appendingPathComponent("Verified/input.rs")
        let modified = Data("late".utf8)
        try modified.write(to: copy)
        XCTAssertThrowsError(try VerifiedCopy.compare(files: entries, inDirectoryFD: fd, name: "Verified"))
        XCTAssertEqual(try Data(contentsOf: copy), modified)
        XCTAssertEqual(try Data(contentsOf: src.appendingPathComponent("input.rs")), bytes)
        XCTAssertEqual(try names(dst), ["Verified"])
    }

    func testComparisonRejectsOtherEntriesLinksAndMissingCopies() throws {
        let (src, dst, fd) = try fixture()
        let files = [record()]
        for name in ["Missing", ".hidden", "../source", "", "a/b"] {
            XCTAssertThrowsError(try VerifiedCopy.compare(files: files, inDirectoryFD: fd, name: name))
        }
        XCTAssertTrue(try names(dst).isEmpty)
        let manager = FileManager.default
        try manager.createSymbolicLink(at: dst.appendingPathComponent("Link"), withDestinationURL: src)
        XCTAssertThrowsError(try VerifiedCopy.compare(files: files, inDirectoryFD: fd, name: "Link"))
        let copied = try folder(dst, "Extra")
        try bytes.write(to: copied.appendingPathComponent("input.rs"))
        try Data().write(to: copied.appendingPathComponent("extra"))
        XCTAssertThrowsError(try VerifiedCopy.compare(files: files, inDirectoryFD: fd, name: "Extra"))
        let original = src.appendingPathComponent("input.rs")
        let linked = try folder(dst, "Linked").appendingPathComponent("input.rs")
        try manager.createSymbolicLink(at: linked, withDestinationURL: original)
        XCTAssertThrowsError(try VerifiedCopy.compare(files: files, inDirectoryFD: fd, name: "Linked"))
        let alias = try folder(dst, "Shared").appendingPathComponent("input.rs")
        try manager.linkItem(at: original, to: alias)
        XCTAssertThrowsError(try VerifiedCopy.compare(files: files, inDirectoryFD: fd, name: "Shared"))
        XCTAssertEqual(try Data(contentsOf: original), bytes)
    }

    func testComparisonRefusesTheOriginalAndDetectsLateReplacements() throws {
        let (src, dst, fd) = try fixture()
        let entries = try Inspector().inspect(src, enabled: ["development"], collectManifest: true).manifest
        let root = open(src.deletingLastPathComponent().path, O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW)
        XCTAssertGreaterThanOrEqual(root, 0)
        defer { close(root) }
        XCTAssertThrowsError(try VerifiedCopy.compare(files: entries, inDirectoryFD: root, name: "source"))
        try VerifiedCopy.copy(from: src, files: entries, toDirectoryFD: fd, name: "Check")
        let replacement = Data("text".utf8)
        XCTAssertThrowsError(try VerifiedCopy.compare(files: entries, inDirectoryFD: fd, name: "Check") { _ in
            do { try replacement.write(to: dst.appendingPathComponent("Check/input.rs"), options: .atomic) }
            catch { XCTFail(error.localizedDescription) }
        })
        XCTAssertThrowsError(try VerifiedCopy.compare(files: entries, inDirectoryFD: fd, name: "Check") { _ in
            do { try FileManager.default.moveItem(at: dst.appendingPathComponent("Check"), to: dst.appendingPathComponent("Renamed")) }
            catch { XCTFail(error.localizedDescription) }
        })
        try VerifiedCopy.compare(files: entries, inDirectoryFD: fd, name: "Renamed")
    }

    func testPreflightRejectsUnsafeNamesAndPaths() throws {
        let (src, dst, fd) = try fixture()
        for path in ["", ".", "..", "../input.rs", "sub/../input.rs", "sub//name", "name/", "/absolute",
                     "x/./y", "bad\\part", "a:b", "nul\0byte", "a/\u{0301}/../x", "x\ny"] {
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record(path)], toDirectoryFD: fd, name: "out"))
        }
        for name in ["", ".hidden", ".", "..", "a/b", "../escape", "a\0b", "a:b", "x\\y"] {
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record()], toDirectoryFD: fd, name: name))
        }
        XCTAssertEqual(try names(dst), [])
    }

    func testPreflightRejectsMixedPoliciesDuplicateNamesAndPrefixCollisions() throws {
        let (src, dst, fd) = try fixture()
        let other = StoragePolicy(extensionID: "development", codec: .lz4, blockBytes: 4096)
        let invalid = InspectedFile(relativePath: "a", policy: policy, logicalBytes: 4, sha256: Data([1]))
        let batches: [[InspectedFile]] = [
            [], [invalid], [record(), record("different.rs", use: other)], [record(), record()],
            [record("d/a"), record("D/b")], [record("D/a"), record("D/A")],
            [record("a"), record("a/b")], [record("a/b"), record("a")],
            [record("café/a"), record("cafe\u{301}/b")],
        ]
        for files in batches {
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "out"))
        }
        XCTAssertEqual(try names(dst), [])
    }

    func testWrongHashAndLengthLeaveOnlyNamedPrivateStaging() throws {
        let (src, dst, fd) = try fixture()
        for wrong in [Data("xxxx".utf8), Data("short".utf8)] {
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record(data: wrong)],
                                                       toDirectoryFD: fd, name: "out")) { error in
                XCTAssertTrue(error.localizedDescription.contains(".smartdisk-copy-"))
            }
        }
        let entries = try names(dst)
        XCTAssertEqual(entries.count, 2)
        for name in entries {
            XCTAssertTrue(name.hasPrefix(".smartdisk-copy-"))
            let info = try FileManager.default.attributesOfItem(atPath: dst.appendingPathComponent(name).path)
            XCTAssertEqual((info[.posixPermissions] as? NSNumber)?.intValue, 0o700)
            XCTAssertEqual(try names(dst.appendingPathComponent(name)), [])
        }
        XCTAssertEqual(try Data(contentsOf: src.appendingPathComponent("input.rs")), bytes)
    }

    func testStaleReplacementCannotEnterStagingEvenWhenLengthMatches() throws {
        let (src, dst, fd) = try fixture()
        let report = try Inspector().inspect(src, enabled: ["development"], collectManifest: true)
        let replacement = Data("late".utf8)
        try replacement.write(to: src.appendingPathComponent("input.rs"), options: .atomic)
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: report.manifest, toDirectoryFD: fd, name: "out"))
        let stage = try XCTUnwrap(names(dst).first)
        XCTAssertTrue(stage.hasPrefix(".smartdisk-copy-"))
        XCTAssertEqual(try names(dst.appendingPathComponent(stage)), [])
        XCTAssertEqual(try Data(contentsOf: src.appendingPathComponent("input.rs")), replacement)
    }

    func testPreviewRejectsIdenticalBytesWithNewIdentityOrPermissions() throws {
        for replace in [false, true] {
            let (src, dst, fd) = try fixture()
            let original = src.appendingPathComponent("input.rs")
            XCTAssertEqual(chmod(original.path, 0o600), 0)
            let files = try Inspector().inspect(src, enabled: ["development"], collectManifest: true).manifest
            XCTAssertEqual(files.count, 1)
            if replace {
                try FileManager.default.moveItem(at: original, to: src.appendingPathComponent("saved.rs"))
                try bytes.write(to: original)
                XCTAssertEqual(chmod(original.path, 0o600), 0)
            } else {
                XCTAssertEqual(chmod(original.path, 0o700), 0)
            }
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "out")) {
                XCTAssertTrue($0.localizedDescription.contains("Repeat the preview"))
            }
            let stage = try XCTUnwrap(names(dst).first)
            XCTAssertTrue(stage.hasPrefix(".smartdisk-copy-"))
            XCTAssertEqual(try names(dst.appendingPathComponent(stage)), [])
            XCTAssertEqual(try Data(contentsOf: original), bytes)
        }
    }

    func testPreviewRejectsAnotherRootEvenForTheSameHardLinkedFile() throws {
        let (src, dst, fd) = try fixture()
        let other = try folder(src.deletingLastPathComponent(), "other")
        let alias = other.appendingPathComponent("input.rs")
        try FileManager.default.linkItem(at: src.appendingPathComponent("input.rs"), to: alias)
        let files = try Inspector().inspect(src, enabled: ["development"], collectManifest: true).manifest
        XCTAssertEqual(files.count, 1)
        XCTAssertThrowsError(try VerifiedCopy.copy(from: other, files: files, toDirectoryFD: fd, name: "wrong"))
        XCTAssertFalse(try names(dst).contains("wrong"))
        try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "right")
        XCTAssertEqual(try Data(contentsOf: dst.appendingPathComponent("right/input.rs")), bytes)
        XCTAssertEqual(try Data(contentsOf: alias), bytes)
    }

    func testHardLinkCannotSplitSQLiteFromItsLog() throws {
        let (src, dst, fd) = try fixture()
        let original = src.appendingPathComponent("writer.sqlite")
        try Data("SQLite format 3\0example".utf8).write(to: original)
        try Data([8]).write(to: src.appendingPathComponent("writer.sqlite-wal"))
        try FileManager.default.linkItem(at: original, to: src.appendingPathComponent("selected.db"))
        let exclude = StorageRule(folder: nil, patterns: ["sqlite"], policy: nil)
        let report = try Inspector(rules: StorageRules(rules: [exclude]))
            .inspect(src, enabled: ["databases"], collectManifest: true)
        let alias = try XCTUnwrap(report.manifest.first { $0.relativePath == "selected.db" })
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [alias], toDirectoryFD: fd, name: "out")) {
            XCTAssertTrue($0.localizedDescription.contains("Hard-linked SQLite"))
        }
        XCTAssertFalse(try names(dst).contains("out"))
    }

    func testSQLiteSidecarsWithLongUnicodeNamesAreCheckedByTheFilesystem() throws {
        let (src, dst, fd) = try fixture()
        let name = String(repeating: "資", count: 84) + ".db"
        let data = Data("SQLite format 3\0example".utf8)
        let database = src.appendingPathComponent(name)
        try data.write(to: database)
        let files = try Inspector().inspect(src, enabled: ["databases"], collectManifest: true).manifest
        XCTAssertEqual(files.map(\.relativePath), [name])
        let wal = src.appendingPathComponent(name + "-wal")
        let sidecar = open(wal.path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0o600)
        if sidecar < 0 && errno == ENAMETOOLONG {
            throw XCTSkip("This filesystem cannot store a component longer than 255 UTF-8 bytes.")
        }
        guard sidecar >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        XCTAssertEqual(close(sidecar), 0)
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "out")) {
            XCTAssertTrue($0.localizedDescription.contains("SQLite side files"))
        }
        XCTAssertFalse(try names(dst).contains("out"))
        XCTAssertEqual(try Data(contentsOf: database), data)
    }

    func testLinkAndSpecialFileInputsAreRejected() throws {
        let (src, dst, fd) = try fixture()
        let file = src.appendingPathComponent("input.rs")
        let link = src.appendingPathComponent("linked")
        let sub = src.appendingPathComponent("sub")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: file)
        try FileManager.default.createSymbolicLink(at: sub, withDestinationURL: src)
        XCTAssertEqual(mkfifo(src.appendingPathComponent("pipe").path, 0o600), 0)
        for item in [record("linked"), record("sub/input.rs"), record("pipe", data: Data())] {
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [item], toDirectoryFD: fd, name: "out"))
        }
        XCTAssertThrowsError(try VerifiedCopy.copy(from: sub, files: [record()], toDirectoryFD: fd, name: "out"))
        XCTAssertFalse(try names(dst).contains("out"))
        XCTAssertEqual(try Data(contentsOf: file), bytes)
    }

    func testOverlappingRootsAreRejected() throws {
        let (src, dst, fd) = try fixture()
        let child = try folder(dst, "inside")
        try bytes.write(to: child.appendingPathComponent("input.rs"))
        for root in [dst, child, src.deletingLastPathComponent()] {
            XCTAssertThrowsError(try VerifiedCopy.copy(from: root, files: [record()], toDirectoryFD: fd, name: "out"))
        }
        XCTAssertEqual(try names(dst), ["inside"])
    }

    func testExistingAndLateDestinationsAreNeverReplaced() throws {
        let (src, dst, fd) = try fixture()
        let existing = try folder(dst, "existing")
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record()], toDirectoryFD: fd, name: "existing"))
        XCTAssertEqual(try names(existing), [])
        let marker = dst.appendingPathComponent("late")
        let sentinel = Data("keep".utf8)
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record()], toDirectoryFD: fd, name: "late") { _ in
            do { try sentinel.write(to: marker, options: .withoutOverwriting) }
            catch { XCTFail(error.localizedDescription) }
        })
        XCTAssertEqual(try Data(contentsOf: marker), sentinel)
    }

    func testSourceReplacementBlocksPublication() throws {
        let (src, dst, fd) = try fixture()
        let replacement = Data("same".utf8)
        let original = src.appendingPathComponent("input.rs")
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record()], toDirectoryFD: fd, name: "out") { _ in
            do { try replacement.write(to: original, options: .atomic) }
            catch { XCTFail(error.localizedDescription) }
        })
        XCTAssertFalse(try names(dst).contains("out"))
        XCTAssertEqual(try Data(contentsOf: original), replacement)
    }

    func testSourceDirectoryReplacementBlocksPublication() throws {
        let (src, dst, fd) = try fixture()
        let moved = src.deletingLastPathComponent().appendingPathComponent("moved")
        let files = try Inspector().inspect(src, enabled: ["development"], collectManifest: true).manifest
        let replacement = Data("late".utf8)
        XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "out") { _ in
            do {
                try FileManager.default.moveItem(at: src, to: moved)
                try FileManager.default.createDirectory(at: src, withIntermediateDirectories: false)
                try replacement.write(to: src.appendingPathComponent("input.rs"))
            } catch { XCTFail(error.localizedDescription) }
        })
        XCTAssertFalse(try names(dst).contains("out"))
        XCTAssertEqual(try Data(contentsOf: src.appendingPathComponent("input.rs")), replacement)
        XCTAssertEqual(try Data(contentsOf: moved.appendingPathComponent("input.rs")), bytes)
    }

    func testReopenedDestinationAndFolderContentsAreVerified() throws {
        for extra in [false, true] {
            let (src, dst, fd) = try fixture()
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: [record()], toDirectoryFD: fd, name: "out") { _ in
                do {
                    let stage = try XCTUnwrap(FileManager.default.contentsOfDirectory(at: dst, includingPropertiesForKeys: nil).first)
                    let path = stage.appendingPathComponent(extra ? "unexpected" : "input.rs")
                    try Data("xxxx".utf8).write(to: path)
                } catch { XCTFail(error.localizedDescription) }
            })
            XCTAssertFalse(try names(dst).contains("out"))
            XCTAssertEqual(try Data(contentsOf: src.appendingPathComponent("input.rs")), bytes)
        }
    }

    func testWidenedStagingDirectoryPermissionsBlockPublication() throws {
        for nested in [false, true] {
            let (src, dst, fd) = try fixture()
            let subdirectory = try folder(src, "nested")
            let file = subdirectory.appendingPathComponent("input.rs")
            try bytes.write(to: file)
            let files = [record("nested/input.rs"), record()]
            XCTAssertThrowsError(try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "out") { _ in
                do {
                    let items = try FileManager.default.contentsOfDirectory(at: dst, includingPropertiesForKeys: nil)
                    let stage = try XCTUnwrap(items.first)
                    let directory = nested ? stage.appendingPathComponent("nested") : stage
                    XCTAssertEqual(chmod(directory.path, 0o755), 0)
                } catch { XCTFail(error.localizedDescription) }
            })
            XCTAssertFalse(try names(dst).contains("out"))
            if !nested {
                let stage = try XCTUnwrap(names(dst).first)
                XCTAssertEqual(try names(dst.appendingPathComponent(stage)), ["nested"])
            }
            XCTAssertEqual(try Data(contentsOf: file), bytes)
        }
    }

    func testPublicationUsesPinnedDirectoryEvenAfterRename() throws {
        let (src, dst, fd) = try fixture()
        let renamed = dst.deletingLastPathComponent().appendingPathComponent("renamed")
        try VerifiedCopy.copy(from: src, files: [record()], toDirectoryFD: fd, name: "out") { _ in
            do {
                try FileManager.default.moveItem(at: dst, to: renamed)
                try FileManager.default.createDirectory(at: dst, withIntermediateDirectories: false)
            } catch { XCTFail(error.localizedDescription) }
        }
        XCTAssertEqual(try names(dst), [])
        XCTAssertEqual(try Data(contentsOf: renamed.appendingPathComponent("out/input.rs")), bytes)
    }

    func testCancellationAfterFirstWriteLeavesNoPublishedFolder() async throws {
        let (src, dst, fd) = try fixture()
        let files = [record()]
        let result = await Task.detached {
            try VerifiedCopy.copy(from: src, files: files, toDirectoryFD: fd, name: "out") { _ in
                withUnsafeCurrentTask { $0?.cancel() }
            }
        }.result
        guard case .failure(let error) = result else { return XCTFail("Cancellation ignored") }
        XCTAssertTrue(error.localizedDescription.contains(".smartdisk-copy-"))
        XCTAssertFalse(try names(dst).contains("out"))
    }
}
