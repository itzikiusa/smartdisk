import Foundation
import SmartDiskEngine
import XCTest

final class BuildPlacementTests: XCTestCase {
    private let key = BuildPlacement.Preference.self
    private let artifact = URL(fileURLWithPath: "/example/projects/build-now/target/example.rlib", isDirectory: false)

    func testSavedBuildSelectionUsesTheSameRulesAsPreview() throws {
        let domain = "com.itzikiusa.test.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let base = StoragePolicy(extensionID: "builds", codec: .lzbitmap, blockBytes: 65536)
        let hot = StoragePolicy(extensionID: "builds", codec: .lz4, blockBytes: 16384)
        let settings = StorageRules(rules: [
            StorageRule(folder: nil, patterns: ["rlib"], policy: base),
            StorageRule(folder: "/example/projects/build-now", patterns: ["*"], policy: hot),
        ])
        defaults.set(["/a", "/b"], forKey: key.stores)
        defaults.set("builds,development", forKey: key.enabled)
        defaults.set(try settings.document(), forKey: key.rules)
        let saved = try XCTUnwrap(UserDefaults.standard.persistentDomain(forName: domain))
        let plan = try BuildPlacement(artifact: artifact, saved: saved)
        XCTAssertEqual(plan.stores, ["/a", "/b"])
        XCTAssertEqual(plan.policy, hot)
        let ordinary = URL(fileURLWithPath: "/example/projects/elsewhere/target/example.rlib", isDirectory: false)
        XCTAssertEqual(try BuildPlacement(artifact: ordinary, saved: saved).policy, base)
        XCTAssertEqual(settings.resolve(artifact, enabled: ["builds"]), plan.policy)
    }

    func testNoUnrequestedFallbackFromMissingSettingsDisabledOrNative() throws {
        let ok: [String: Any] = [key.enabled: "builds", key.stores: ["/private/volume"]]
        XCTAssertEqual(try BuildPlacement(artifact: artifact, saved: ok).policy.extensionID, "builds")
        let invalid: [String: Any] = [key.enabled: "development", key.rules: 4, key.stores: ["relative"]]
        for (field, value) in invalid {
            var saved = ok
            saved[field] = value
            XCTAssertThrowsError(try BuildPlacement(artifact: artifact, saved: saved))
        }
        XCTAssertThrowsError(try BuildPlacement(artifact: artifact, saved: [key.enabled: "builds"]))
        for policy in [nil, StoragePolicy(extensionID: "development", codec: .lz4, blockBytes: 4096)] {
            let rules = StorageRules(rules: [StorageRule(folder: nil, patterns: ["rlib"], policy: policy)])
            XCTAssertThrowsError(try BuildPlacement(artifact: artifact, rules: rules, stores: ["/v"]))
        }
    }
}
