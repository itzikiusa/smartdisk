import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest
@testable import SmartDisk

final class StorageRulesViewTests: XCTestCase {
    func testExamplesAreEditableAndLeaveExtensionChoicesAlone() throws {
        for example in StorageRuleDraft.Example.allCases {
            let draft = StorageRuleDraft(preference: "", example: example)
            let saved = try draft.applying(to: StorageRules())
            let rule = try XCTUnwrap(saved.rules.first)
            XCTAssertNil(rule.folder)
            XCTAssertFalse(rule.patterns.isEmpty)
            XCTAssertEqual(rule.policy == nil, example == .media)
            XCTAssertEqual(draft.updatedPreference(""), "")
            if let policy = rule.policy {
                let profile = try XCTUnwrap(SmartDiskExtensions.all.first { $0.id == policy.extensionID })
                XCTAssertEqual(policy.codec, profile.codec)
                XCTAssertEqual(policy.blockBytes, profile.blockBytes)
            }
        }
    }

    func testDraftPreservesCustomPolicyAndNormalizesPatternsWhenSaving() throws {
        var draft = StorageRuleDraft(preference: "builds")
        draft.patterns = "RS, .rlib, *.Tar.GZ, *"
        draft.codec = .lzfse
        draft.blockBytes = 128 * 1024
        let initial = try draft.applying(to: StorageRules())
        let rule = try XCTUnwrap(initial.rules.first)
        XCTAssertEqual(rule.patterns, ["rs", "rlib", "tar.gz", "*"])
        var editing = StorageRuleDraft(preference: "databases", rule: rule)
        XCTAssertEqual(editing.extensionID, "builds")
        XCTAssertEqual(editing.codec, .lzfse)
        XCTAssertEqual(editing.blockBytes, 128 * 1024)
        editing.patterns = ".swift"
        let modified = try editing.applying(to: initial)
        XCTAssertEqual(modified.rules.map(\.id), [rule.id])
        XCTAssertEqual(modified.rules.first?.patterns, ["swift"])
        XCTAssertEqual(modified.rules.first?.policy, rule.policy)
        XCTAssertThrowsError(try editing.applying(to: StorageRules()))
    }

    func testFolderOverrideCopiesAndCanExcludeAGeneralRule() throws {
        let draft = StorageRuleDraft(preference: "builds", example: .rust)
        let base = try draft.applying(to: StorageRules())
        let source = try XCTUnwrap(base.rules.first)
        var special = StorageRuleDraft(preference: "builds", folder: "/projects/My app", rule: source)
        XCTAssertNotEqual(special.id, source.id)
        XCTAssertFalse(special.editing)
        XCTAssertEqual(special.codec, try XCTUnwrap(source.policy).codec)
        special.usesVolume = false
        let combined = try special.applying(to: base)
        XCTAssertEqual(combined.rules.first, source)
        XCTAssertNil(combined.resolve(URL(fileURLWithPath: "/projects/My app/sub/file.rlib"), enabled: ["rust"]))
        XCTAssertEqual(combined.resolve(URL(fileURLWithPath: "/projects/Other/file.rlib"), enabled: ["rust"]),
                       source.policy)
        let saved = try XCTUnwrap(combined.rules.last)
        var edited = StorageRuleDraft(preference: "builds", rule: saved)
        XCTAssertFalse(edited.usesVolume)
        XCTAssertEqual(edited.folder, special.folder)
        edited.folder = nil
        XCTAssertThrowsError(try edited.applying(to: combined))
    }

    func testExtensionChangesResetTheOptInAndItsSettings() throws {
        var draft = StorageRuleDraft(preference: "development", example: .rust)
        draft.enableOnSave = true
        XCTAssertEqual(draft.updatedPreference("development"), "development,rust")
        draft.usesVolume = false
        XCTAssertEqual(draft.updatedPreference("development"), "development")
        draft.usesVolume = true
        draft.codec = .raw
        draft.blockBytes = 4 * 1024
        draft.selectExtension("databases")
        XCTAssertEqual(draft.updatedPreference("development"), "development")
        XCTAssertFalse(draft.enableOnSave)
        let profile = try XCTUnwrap(SmartDiskExtensions.all.first { $0.id == "databases" })
        XCTAssertEqual(draft.codec, profile.codec)
        XCTAssertEqual(draft.blockBytes, profile.blockBytes)
    }

    func testBlankSuffixesAndDuplicateRulesAreRejected() throws {
        var draft = StorageRuleDraft(preference: "builds", example: .rust)
        let base = try draft.applying(to: StorageRules())
        for pattern in ["", "rlib", ".RMETA", "cpp,,h", "swift, ", "rs,*.rs", "bad*"] {
            draft = StorageRuleDraft(preference: "builds")
            draft.patterns = pattern
            XCTAssertThrowsError(try draft.applying(to: base), pattern)
        }
    }
}
