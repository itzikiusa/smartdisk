import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest
@testable import SmartDisk

final class DedupChoiceTests: XCTestCase, @unchecked Sendable {
    func testAutomaticFollowsExtensionAndExplicitSettingsStayFixed() {
        var setup = VolumeCreation(preference: "builds")
        XCTAssertNil(setup.deduplicate)
        for id in ["builds", "go", "rust", "development", "databases"] {
            setup.extensionID = id
            XCTAssertEqual(setup.effectiveDeduplication, ["builds", "go", "rust"].contains(id))
        }
        setup.deduplicate = false
        setup.extensionID = "rust"
        XCTAssertEqual(setup.effectiveDeduplication, false)
        setup.deduplicate = true
        setup.extensionID = "databases"
        XCTAssertEqual(setup.effectiveDeduplication, true)
        setup.deduplicate = nil
        XCTAssertEqual(setup.effectiveDeduplication, false)
    }

    func testCreateArgumentsSendOnlyExplicitChoices() {
        let defaults = ["create", "/Store", "go", "128"]
        XCTAssertEqual(VolumeAction.create(extensionID: "go", gib: 128).arguments(path: "/Store"), defaults)
        for enabled in [false, true] {
            let options = ["--dedup", enabled ? "on" : "off"]
            let only = VolumeAction.create(extensionID: "go", gib: 128, deduplicate: enabled)
            XCTAssertEqual(only.arguments(path: "/Store"), defaults + options)
            let all = VolumeAction.create(extensionID: "go", gib: 128, codec: .raw, blockKiB: 16,
                                          deduplicate: enabled)
            XCTAssertEqual(all.arguments(path: "/Store"), defaults + ["--codec", "raw", "--block-kib", "16"] + options)
        }
    }

    func testEditCopyAndCreatePreserveAutomaticAndExplicitRuleSelections() throws {
        let choices: [Bool?] = [nil, true, false]
        for id in ["rust", "databases"] {
            for choice in choices {
                var draft = StorageRuleDraft(preference: id)
                draft.patterns = "data"
                draft.deduplicate = choice
                let original = try draft.applying(to: StorageRules())
                let reopened = try StorageRules(document: original.document())
                let rule = try XCTUnwrap(reopened.rules.first)
                let policy = try XCTUnwrap(rule.policy)
                XCTAssertEqual(policy.deduplicateOverride, choice)
                XCTAssertEqual(policy.deduplicate, choice ?? (id == "rust"))

                let creation = VolumeCreation(preference: "builds", preset: policy)
                XCTAssertEqual(creation.deduplicate, choice)
                XCTAssertEqual(creation.effectiveDeduplication, policy.deduplicate)
                var edit = StorageRuleDraft(preference: "builds", rule: rule)
                XCTAssertEqual(edit.deduplicate, choice)
                edit.patterns = "bin"
                let updated = try edit.applying(to: reopened)
                XCTAssertEqual(updated.rules.first?.policy?.deduplicateOverride, choice)
                var copy = StorageRuleDraft(preference: "builds", folder: "/work", rule: rule)
                XCTAssertEqual(copy.deduplicate, choice)
                copy.deduplicate = !policy.deduplicate
                let combined = try copy.applying(to: reopened)
                XCTAssertEqual(combined.rules.first?.policy?.deduplicateOverride, choice)
                let file = URL(fileURLWithPath: "/work/output.data")
                XCTAssertEqual(combined.resolve(file, enabled: [id])?.deduplicate, !policy.deduplicate)
            }
        }
    }

    func testRuleExtensionChangeResetsOverrideAndNativeRulesIgnoreIt() throws {
        var draft = StorageRuleDraft(preference: "databases", example: .sqlite)
        draft.deduplicate = false
        draft.selectExtension("builds")
        XCTAssertNil(draft.deduplicate)
        let defaults = try draft.applying(to: StorageRules())
        XCTAssertEqual(defaults.rules.first?.policy?.deduplicate, true)
        draft.deduplicate = true
        draft.usesVolume = false
        let native = try draft.applying(to: StorageRules())
        XCTAssertNil(native.rules.first?.policy)
    }

    @MainActor
    func testHelperMustConfirmExplicitValueBeforeFirstMount() async throws {
        let manager = FileManager.default
        let parent = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try manager.createDirectory(at: parent, withIntermediateDirectories: false)
        defer { try? manager.removeItem(at: parent) }
        let helper = parent.appendingPathComponent("smartdisk-volume")
        // A local helper fixture records attempted mounts without mounting any filesystem.
        let program = #"""
        #!/bin/sh
        set -eu
        mounted=false
        case "$1" in
            create)
                [ "$#" -eq 6 ] && [ "$5" = "--dedup" ] || exit 8
                /bin/mkdir "$2"
                printf '%s' "$6" > "$2/choice" ;;
            mount)
                : > "$2/mount-called"
                mounted=true ;;
            *) exit 9 ;;
        esac
        case "$2" in
            */Missing*) shared=null ;;
            */ReportedOn*) shared=true ;;
            *) shared=false ;;
        esac
        printf '{"path":"%s","mountpoint":"%s/Volume","id":"go","mounted":%s,"capacity_bytes":8589934592,"physical_bytes":8192,"shared_blocks":%s}\n' "$2" "$2" "$mounted" "$shared"
        """#
        try program.write(to: helper, atomically: true, encoding: .utf8)
        try manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: helper.path)
        let domain = "SmartDiskTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let library = VolumeLibrary(client: VolumeClient(executable: helper), defaults: defaults)
        let reports: [(Bool?, String)] = [(true, "ReportedOn"), (false, "ReportedOff"), (nil, "Missing")]
        for (reported, prefix) in reports {
            for request in [false, true] {
                let name = prefix + (request ? "-on" : "-off")
                let store = parent.appendingPathComponent(name)
                library.create(in: parent, name: name, extensionID: "go", gib: 8, deduplicate: request)
                await library.inFlight?.value
                let expected = reported == request
                XCTAssertEqual(try String(contentsOf: store.appendingPathComponent("choice"), encoding: .utf8),
                               request ? "on" : "off")
                XCTAssertTrue(library.locations.contains(store.path))
                XCTAssertEqual(library.status?.mounted, expected)
                XCTAssertEqual(manager.fileExists(atPath: store.appendingPathComponent("mount-called").path), expected)
                if expected { XCTAssertNil(library.failure) }
                else { XCTAssertTrue(library.failure?.contains("settings differ") == true) }
            }
        }
    }
}
