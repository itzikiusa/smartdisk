import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest
@testable import SmartDisk

final class VolumeClientTests: XCTestCase, @unchecked Sendable {
    private func fixture() throws -> (VolumeClient, URL) {
        let manager = FileManager.default
        let parent = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try manager.createDirectory(at: parent, withIntermediateDirectories: false)
        addTeardownBlock { try FileManager.default.removeItem(at: parent) }
        let store = parent.appendingPathComponent("Alice's build $(exit) & artifacts", isDirectory: true)
        let helper = parent.appendingPathComponent("smartdisk-volume")
        // Shell test double checks that paths stay single arguments. No volume is mounted.
        let program = #"""
        #!/bin/sh
        set -eu
        mounted=false
        extra=""
        case "$1" in
            create) [ "$3" = "builds" ] && [ "$4" = 32 ] || exit 4
                    if [ "$#" -eq 8 ]; then
                        [ "$5" = "--codec" ] && { [ "$6" = "lz4" ] || [ "$6" = "raw" ]; } &&
                        [ "$7" = "--block-kib" ] && [ "$8" = "32" ] || exit 4
                        mkdir "$2"
                        touch "$2/custom"
                    else
                        [ "$#" -eq 4 ] || exit 4
                        mkdir "$2"
                    fi ;;
            status) [ "$#" -eq 2 ] || exit 3
                    if [ -e "$2/verbose" ]; then
                        printf 'A diagnostic ' >&2
                        /usr/bin/awk 'BEGIN { for (i=0; i<65536; i++) printf "abcd" }' >&2
                    fi
                    if [ -e "$2/invalid" ]; then printf 'bad data'; exit 0; fi
                    if [ -e "$2/redirect" ]; then set -- status "/different/store"; fi
                    if [ -e "$2/pending" ]; then extra=',"cleanup_pending":true'; fi
                    if [ -e "$2/unclean" ]; then
                        extra=',"verification_required":true,"recovery_notice":"Preserve the whole folder."'
                    fi
                    if [ -e "$2/storage-error" ]; then extra="$extra"',"storage_error":"Storage I/O failed"'; fi
                    if [ -e "$2/mounted" ]; then mounted=true; fi ;;
            mount)  if [ -e "$2/deny" ]; then echo "Cannot mount" >&2; exit 2; fi
                    touch "$2/mounted"
                    mounted=true ;;
            eject)  if [ -e "$2/pending" ]; then rm "$2/pending"
                    else echo "Volume in use" >&2; exit 1; fi ;;
            verify) [ "$#" -eq 2 ] || exit 3
                    if [ -e "$2/damaged" ]; then echo "Corrupt block" >&2; exit 9; fi
                    extra=',"verification_required":false'
                    if [ -e "$2/unclean" ]; then
                        rm "$2/unclean"
                        extra="$extra"',"recovery_notice":"Compare recent files."'
                    fi ;;
            export) [ "$#" -eq 3 ] || exit 3
                    touch "$2/export-called"
                    if [ -e "$2/damaged" ]; then echo "Corrupt block" >&2; exit 9; fi
                    if [ -e "$2/unclean" ]; then rm "$2/unclean"; fi
                    extra=',"verification_required":false'
                    set -C
                    printf 'recovery image' > "$3" ;;
            *) exit 8 ;;
        esac
        usage=null
        if [ "$mounted" = true ]; then usage=196608; fi
        printf '{"path":"%s","mountpoint":"%s/Volume","id":"builds","mounted":%s,"capacity_bytes":34359738368,"physical_bytes":8192,"used_bytes":%s,"block_bytes":32768,"shared_blocks":true,"codec":"lz4","engine":"rust","host_available_bytes":123456789%s}\n' "$2" "$2" "$mounted" "$usage" "$extra"
        if [ -e "$2/oversized" ]; then
            /usr/bin/awk 'BEGIN { for (i=0; i<65536; i++) printf "    " }'
        fi
        if [ -e "$2/failed" ]; then exit 7; fi
        """#
        try program.write(to: helper, atomically: true, encoding: .utf8)
        try manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: helper.path)
        return (VolumeClient(executable: helper), store)
    }

    func testHelperReceivesPathsVerbatimAndPropagatesErrors() async throws {
        let (client, store) = try fixture()
        let result = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
        XCTAssertEqual(result.path, store.path)
        XCTAssertEqual(result.capacityBytes, 34_359_738_368)
        XCTAssertEqual(result.physicalBytes, 8192)
        XCTAssertNil(result.usedBytes)
        let mounted = try await client.run(.mount, in: store)
        XCTAssertTrue(mounted.mounted)
        XCTAssertEqual(mounted.usedBytes, 196608)
        XCTAssertEqual(mounted.blockBytes, 32768)
        XCTAssertEqual(mounted.codec, "lz4")
        XCTAssertEqual(mounted.codecTitle, Codec.lz4.title)
        XCTAssertEqual(mounted.sharedBlocks, true)
        XCTAssertTrue(mounted.accessible)
        XCTAssertEqual(mounted.engineLabel(bundleID: "com.itzikiusa.smartdisk.rust"), "Managed by SmartDisk Rust")
        XCTAssertEqual(mounted.engineLabel(bundleID: "com.itzikiusa.smartdisk.blood"),
                       "Managed by SmartDisk Rust · This app uses Blood")
        XCTAssertEqual(result.engineLabel(bundleID: nil), "Rust engine")
        do {
            _ = try await client.run(.eject, in: store)
            XCTFail("A failed eject must surface the error")
        } catch {
            XCTAssertEqual(error.localizedDescription, "Volume in use")
        }
    }

    func testCreateArgumentsAllowIndependentOverrides() {
        let path = "/tmp/Alice’s local builds"
        let defaults = ["create", path, "builds", "128"]
        XCTAssertEqual(VolumeAction.create(extensionID: "builds", gib: 128).arguments(path: path), defaults)
        XCTAssertEqual(VolumeAction.checkpoint.arguments(path: path), ["checkpoint", path])
        for codec in Codec.available {
            let action = VolumeAction.create(extensionID: "builds", gib: 128, codec: codec)
            XCTAssertEqual(action.arguments(path: path), defaults + ["--codec", codec.name])
        }
        XCTAssertEqual(VolumeCreation.blockSizesKiB, [4, 8, 16, 32, 64, 128])
        for size in VolumeCreation.blockSizesKiB {
            let action = VolumeAction.create(extensionID: "builds", gib: 128, blockKiB: size)
            XCTAssertEqual(action.arguments(path: path), defaults + ["--block-kib", String(size)])
        }
        let raw = VolumeAction.create(extensionID: "builds", gib: 128, codec: .raw, blockKiB: 4)
        XCTAssertEqual(raw.arguments(path: path), defaults + ["--codec", "raw", "--block-kib", "4"])
    }

    func testAutomaticSettingsFollowExtensionWhileExplicitChoicesStayFixed() {
        var setup = VolumeCreation(preference: "builds,databases")
        XCTAssertNil(setup.blockKiB)
        XCTAssertNil(setup.codec)
        XCTAssertTrue(setup.supported)
        XCTAssertEqual(setup.effectiveCodec, setup.choice?.codec)
        XCTAssertEqual(setup.effectiveBlockKiB, setup.choice.map { $0.blockBytes / 1024 })
        setup.codec = .raw
        setup.extensionID = "databases"
        XCTAssertEqual(setup.effectiveCodec, .raw)
        XCTAssertEqual(setup.effectiveBlockKiB, setup.choice.map { $0.blockBytes / 1024 })
        setup.blockKiB = 128
        setup.codec = nil
        setup.extensionID = "development"
        XCTAssertEqual(setup.effectiveCodec, setup.choice?.codec)
        XCTAssertEqual(setup.effectiveBlockKiB, 128)
        for codec in Codec.allCases {
            setup.codec = codec
            XCTAssertEqual(setup.supported, codec.isAvailable)
        }
        setup.codec = nil
        setup.blockKiB = 12
        XCTAssertFalse(setup.supported)
    }

    func testRulePresetsSeedExactSettingsAndRejectFractionalKiB() {
        let preset = StoragePolicy(extensionID: "databases", codec: .lzfse, blockBytes: 16 * 1024)
        let setup = VolumeCreation(preference: "builds", preset: preset)
        XCTAssertEqual(setup.extensionID, "databases")
        XCTAssertEqual(setup.codec, .lzfse)
        XCTAssertEqual(setup.blockKiB, 16)
        XCTAssertTrue(setup.supported)
        let invalid = StoragePolicy(extensionID: "builds", codec: .raw, blockBytes: 4097)
        XCTAssertFalse(VolumeCreation(preference: "builds", preset: invalid).supported)
    }

    @MainActor
    func testCustomCodecAndBlockSizeReachHelperAndMountedStatus() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        library.create(in: store.deletingLastPathComponent(), name: store.lastPathComponent,
                       extensionID: "builds", gib: 32, codec: .lz4, blockKiB: 32)
        await library.inFlight?.value
        XCTAssertNil(library.failure)
        XCTAssertTrue(FileManager.default.fileExists(atPath: store.appendingPathComponent("custom").path))
        XCTAssertEqual(library.status?.codec, "lz4")
        XCTAssertEqual(library.status?.blockBytes, 32_768)
        XCTAssertEqual(library.status?.mounted, true)
    }

    @MainActor
    func testMismatchedCreationResponseLeavesSavedVolumeEjected() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        // The test helper always returns lz4, ignoring this request for raw blocks.
        library.create(in: store.deletingLastPathComponent(), name: store.lastPathComponent,
                       extensionID: "builds", gib: 32, codec: .raw, blockKiB: 32)
        await library.inFlight?.value
        XCTAssertEqual(library.locations, [store.path])
        XCTAssertEqual(library.status?.mounted, false)
        XCTAssertTrue(library.failure?.contains("settings differ") == true)
        XCTAssertFalse(FileManager.default.fileExists(atPath: store.appendingPathComponent("mounted").path))
    }

    func testUnsupportedCreateSettingsLeaveDestinationUntouched() async throws {
        let (client, store) = try fixture()
        var actions = [VolumeAction.create(extensionID: "builds", gib: 32, blockKiB: 3)]
        for codec in Codec.allCases where !codec.isAvailable {
            actions.append(.create(extensionID: "builds", gib: 32, codec: codec))
        }
        for action in actions {
            do {
                _ = try await client.run(action, in: store)
                XCTFail("Unsupported settings must fail before creating the volume")
            } catch is VolumeError {}
            XCTAssertFalse(FileManager.default.fileExists(atPath: store.path))
        }
    }

    func testLargeOutputDrainsBothPipesAndPreservesExitStatus() async throws {
        let (client, store) = try fixture()
        try FileManager.default.createDirectory(at: store, withIntermediateDirectories: false)
        try Data().write(to: store.appendingPathComponent("verbose"))
        let state = try await client.run(.status, in: store)
        XCTAssertEqual(state.path, store.path)

        // Even a valid JSON prefix with a large whitespace suffix exceeds the protocol limit.
        try Data().write(to: store.appendingPathComponent("oversized"))
        do {
            _ = try await client.run(.status, in: store)
            XCTFail("Oversized output must fail even with a valid JSON prefix")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("too much data"))
        }

        try Data().write(to: store.appendingPathComponent("failed"))
        do {
            _ = try await client.run(.status, in: store)
            XCTFail("The nonzero exit must take precedence over the oversized JSON response")
        } catch {
            XCTAssertTrue(error.localizedDescription.hasPrefix("A diagnostic "))
            XCTAssertEqual(error.localizedDescription.utf8.count, 2_048)
        }
    }

    func testExistingFolderCannotBeOverwritten() async throws {
        let (client, store) = try fixture()
        try FileManager.default.createDirectory(at: store, withIntermediateDirectories: false)
        let marker = store.appendingPathComponent("original")
        try Data([7]).write(to: marker)
        do {
            _ = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
            XCTFail("Must refuse an existing folder before invoking the helper")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("already in use"))
        }
        XCTAssertEqual(try Data(contentsOf: marker), Data([7]))
    }

    func testExportRefusesExistingPathsAndStorageDescendantsBeforeCallingHelper() async throws {
        let (client, store) = try fixture()
        let manager = FileManager.default
        let parent = store.deletingLastPathComponent()
        let nested = store.appendingPathComponent("nested", isDirectory: true)
        try manager.createDirectory(at: nested, withIntermediateDirectories: true)
        let alias = parent.appendingPathComponent("shortcut", isDirectory: true)
        try manager.createSymbolicLink(at: alias, withDestinationURL: nested)
        let existing = parent.appendingPathComponent("original.raw")
        try Data([42]).write(to: existing)
        let dangling = parent.appendingPathComponent("link.raw")
        let missing = parent.appendingPathComponent("missing")
        try manager.createSymbolicLink(at: dangling, withDestinationURL: missing)

        let candidates = [
            existing, dangling, store.appendingPathComponent("same.raw"), nested.appendingPathComponent("inside.raw"),
            alias.appendingPathComponent("indirect.raw"), parent.appendingPathComponent("wrong.txt")
        ]
        for destination in candidates {
            do {
                _ = try await client.run(.export(destination), in: store)
                XCTFail("Accepted an unsafe export destination")
            } catch is VolumeError {}
        }
        XCTAssertFalse(manager.fileExists(atPath: store.appendingPathComponent("export-called").path))
        XCTAssertFalse(manager.fileExists(atPath: missing.path))
        XCTAssertEqual(try Data(contentsOf: existing), Data([42]))
    }

    @MainActor
    func testOfflineExportChecksBlocksAndLeavesVolumeEjected() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        _ = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
        let destination = store.deletingLastPathComponent().appendingPathComponent("Alice's $(exit) & archive.raw")
        let damaged = store.appendingPathComponent("damaged")
        try Data().write(to: damaged)
        try Data().write(to: store.appendingPathComponent("unclean"))
        library.open(store)
        await library.inFlight?.value
        XCTAssertEqual(library.status?.canExport, true)
        library.export(to: destination)
        await library.inFlight?.value
        XCTAssertEqual(library.failure, "Corrupt block")
        XCTAssertNil(library.exportedImage)
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.path))
        XCTAssertFalse(library.canMount)

        try FileManager.default.removeItem(at: damaged)
        library.export(to: destination)
        await library.inFlight?.value
        XCTAssertNil(library.failure)
        XCTAssertEqual(library.exportedImage, destination)
        XCTAssertEqual(library.verification, .passed)
        XCTAssertEqual(library.status?.mounted, false)
        XCTAssertEqual(try Data(contentsOf: destination), Data("recovery image".utf8))
        library.toggleMount()
        await library.inFlight?.value
        XCTAssertEqual(library.status?.mounted, true)
        XCTAssertNil(library.exportedImage)
        library.export(to: destination)
        XCTAssertNil(library.inFlight)
    }

    @MainActor
    func testStorageErrorBlocksAccessAndNewJobsWhileAllowingEject() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        _ = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
        let mounted = store.appendingPathComponent("mounted")
        try Data().write(to: mounted)
        library.open(store)
        await library.inFlight?.value
        XCTAssertTrue(library.status?.accessible == true)
        try Data().write(to: store.appendingPathComponent("storage-error"))
        library.refreshMountedVolume()
        await library.inFlight?.value
        XCTAssertEqual(library.status?.storageError, "Storage I/O failed")
        XCTAssertEqual(library.status?.mounted, true)
        XCTAssertEqual(library.status?.accessible, false)
        library.toggleMount()
        await library.inFlight?.value
        XCTAssertEqual(library.failure, "Volume in use")
        XCTAssertEqual(library.status?.accessible, false)
        library.refreshMountedVolume()
        XCTAssertNil(library.inFlight)
        XCTAssertEqual(library.failure, "Volume in use")

        try FileManager.default.removeItem(at: mounted)
        try Data().write(to: store.appendingPathComponent("pending"))
        library.refresh(store.path)
        await library.inFlight?.value
        XCTAssertEqual(library.status?.cleanupPending, true)
        XCTAssertEqual(library.status?.storageError, "Storage I/O failed")
        library.toggleMount()
        await library.inFlight?.value
        XCTAssertEqual(library.status?.needsEject, false)
        library.refresh(store.path)
        await library.inFlight?.value
        XCTAssertEqual(library.status?.canExport, false)
        XCTAssertFalse(library.canMount)
        library.export(to: store.deletingLastPathComponent().appendingPathComponent("new.raw"))
        XCTAssertNil(library.inFlight)
        library.toggleMount()
        XCTAssertNil(library.inFlight)
    }

    func testMissingHelperDoesNotCreateAStore() async throws {
        let (_, store) = try fixture()
        do {
            _ = try await VolumeClient(executable: nil).run(.create(extensionID: "builds", gib: 32), in: store)
            XCTFail("The app needs its volume helper to create a store")
        } catch {
            XCTAssertTrue(error.localizedDescription.contains("helper is missing"))
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: store.path))
    }

    @MainActor
    func testLibraryRejectsInvalidOrUnrelatedVolumes() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        try FileManager.default.createDirectory(at: store, withIntermediateDirectories: false)
        for name in ["invalid", "redirect"] {
            let marker = store.appendingPathComponent(name)
            try Data().write(to: marker)
            library.open(store)
            await library.inFlight?.value
            XCTAssertTrue(library.failure?.contains("verify the response") == true)
            XCTAssertTrue(library.locations.isEmpty)
            XCTAssertNil(library.status)
            try FileManager.default.removeItem(at: marker)
        }
    }

    @MainActor
    func testVerificationRequiredBlocksMountUntilSuccessfulCheck() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        _ = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
        let damaged = store.appendingPathComponent("damaged")
        try Data().write(to: store.appendingPathComponent("unclean"))
        try Data().write(to: damaged)
        library.open(store)
        await library.inFlight?.value
        XCTAssertEqual(library.status?.verificationRequired, true)
        XCTAssertEqual(library.status?.recoveryNotice, "Preserve the whole folder.")
        XCTAssertFalse(library.canMount)
        library.toggleMount()
        XCTAssertNil(library.inFlight)

        library.verify()
        await library.inFlight?.value
        XCTAssertEqual(library.verification, .failed)
        XCTAssertEqual(library.failure, "Corrupt block")
        XCTAssertFalse(library.canMount)
        XCTAssertEqual(library.locations, [store.path])

        try FileManager.default.removeItem(at: damaged)
        library.verify()
        await library.inFlight?.value
        XCTAssertNil(library.failure)
        XCTAssertEqual(library.verification, .passed)
        XCTAssertEqual(library.status?.recoveryNotice, "Compare recent files.")
        XCTAssertTrue(library.canMount)
        XCTAssertEqual(library.status?.mounted, false)
        library.toggleMount()
        await library.inFlight?.value
        XCTAssertEqual(library.status?.mounted, true)
        library.verify()
        XCTAssertNil(library.inFlight)
    }

    @MainActor
    func testPendingCleanupNeedsEjectBeforeMountingOrForgetting() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        _ = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
        try Data().write(to: store.appendingPathComponent("pending"))
        library.open(store)
        await library.inFlight?.value
        XCTAssertEqual(library.status?.mounted, false)
        XCTAssertEqual(library.status?.needsEject, true)
        XCTAssertEqual(library.status?.accessible, false)
        library.verify()
        XCTAssertNil(library.inFlight)
        library.forgetLocation(store.path)
        XCTAssertEqual(library.locations, [store.path])

        library.toggleMount()
        await library.inFlight?.value
        XCTAssertNil(library.failure)
        XCTAssertEqual(library.status?.needsEject, false)
        XCTAssertEqual(library.status?.mounted, false)
        library.forgetLocation(store.path)
        XCTAssertTrue(library.locations.isEmpty)
    }

    @MainActor
    func testLibraryReopensSavedVolumeAndRetainsBusyMount() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        library.create(in: store.deletingLastPathComponent(), name: store.lastPathComponent,
                       extensionID: "builds", gib: 32)
        XCTAssertTrue(library.busy)
        await library.inFlight?.value
        XCTAssertNil(library.failure)
        XCTAssertEqual(library.locations, [store.path])
        XCTAssertEqual(library.status?.mounted, true)

        let next = VolumeLibrary(client: client, defaults: defaults)
        XCTAssertEqual(next.locations, [store.path])
        next.open(store)
        await next.inFlight?.value
        XCTAssertEqual(next.screen, .volume(store.path))
        XCTAssertEqual(next.status?.mounted, true)
        next.toggleMount()
        await next.inFlight?.value
        XCTAssertEqual(next.failure, "Volume in use")
        XCTAssertEqual(next.status?.mounted, true)
        next.forgetLocation(store.path)
        XCTAssertEqual(next.locations, [store.path])
    }

    @MainActor
    func testFailedMountDoesNotLoseSavedLocationOrDeleteData() async throws {
        let (client, store) = try fixture()
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: client, defaults: defaults)
        _ = try await client.run(.create(extensionID: "builds", gib: 32), in: store)
        let marker = store.appendingPathComponent("deny")
        try Data([9]).write(to: marker)
        library.open(store)
        await library.inFlight?.value
        library.toggleMount()
        await library.inFlight?.value
        XCTAssertEqual(library.failure, "Cannot mount")
        XCTAssertEqual(library.locations, [store.path])
        XCTAssertEqual(library.status?.mounted, false)
        library.forgetLocation(store.path)
        XCTAssertTrue(library.locations.isEmpty)
        XCTAssertEqual(try Data(contentsOf: marker), Data([9]))
    }

    func testTerminalSnippetQuotesTheHelperAndStorageFolder() {
        let command = VolumeLocation.runPrefix(helper: "/My Tools/smartdisk-volume", store: "/Alice's/$(echo) & cache")
        XCTAssertEqual(command, #"'/My Tools/smartdisk-volume' run '/Alice'\''s/$(echo) & cache' --"#)
    }

    func testInvalidFolderNamesAndExtensionPreferences() {
        XCTAssertEqual(SmartDiskExtensions.suggestedID(in: ""), "builds")
        XCTAssertTrue(SmartDiskExtensions.enabled(in: "").isEmpty)
        XCTAssertEqual(VolumeLocation.suggestedSize(for: "builds"), 128)
        XCTAssertEqual(VolumeLocation.suggestedSize(for: "development"), 32)
        for name in ["", "..", ".", ".hidden", " name", "name ", "a/b", "a:b", "a\nb", "a\0b"] {
            XCTAssertFalse(VolumeLocation.validName(name))
        }
        XCTAssertTrue(VolumeLocation.validName("Project's builds"))
        XCTAssertTrue(SmartDiskExtensions.enabled(in: "").isEmpty)
        XCTAssertEqual(SmartDiskExtensions.suggestedID(in: "development,builds,databases"), "builds")
        XCTAssertEqual(SmartDiskExtensions.suggestedID(in: "databases"), "databases")
        XCTAssertEqual(VolumeLocation.sizes, [8, 32, 128, 256, 512])
        let enabled = SmartDiskExtensions.changing("development", id: "builds", to: true)
        XCTAssertEqual(SmartDiskExtensions.enabled(in: enabled), ["development", "builds"])
        XCTAssertEqual(SmartDiskExtensions.changing(enabled, id: "builds", to: false), "development")
    }
}
