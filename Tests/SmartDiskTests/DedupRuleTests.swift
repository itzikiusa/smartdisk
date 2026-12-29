import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class DedupRuleTests: XCTestCase {
    private let profiles = ["builds": true, "go": true, "rust": true, "development": false, "databases": false]

    private func policy(_ id: String, _ setting: Bool? = nil) -> StoragePolicy {
        StoragePolicy(extensionID: id, codec: .raw, blockBytes: 4096, deduplicate: setting)
    }

    private func file(_ suffix: String) -> URL {
        URL(fileURLWithPath: "/example/file.\(suffix)", isDirectory: false)
    }

    private func document(_ entry: String) -> Data {
        Data(#"{"version":1,"rules":[\#(entry)]}"#.utf8)
    }

    func testAutomaticAndExplicitDefaultsIdentifyOneVolumeButRemainDistinctRules() throws {
        for (id, standard) in profiles {
            let automatic = policy(id)
            let same = policy(id, standard)
            let other = policy(id, !standard)
            XCTAssertEqual(automatic.deduplicate, standard)
            XCTAssertNil(automatic.deduplicateOverride)
            XCTAssertEqual(same.deduplicateOverride, standard)
            XCTAssertEqual(automatic, same)
            XCTAssertNotEqual(other, same)
            XCTAssertEqual(Set([automatic, same, other]).count, 2)
            XCTAssertEqual(automatic.key, "\(id)-raw-4096")
            XCTAssertEqual(automatic.key, same.key)
            XCTAssertEqual(other.key, automatic.key + (standard ? "-separate" : "-shared"))
            let original = StorageRule(folder: nil, patterns: ["bin"], policy: automatic)
            var edited = original
            edited.policy = same
            XCTAssertNotEqual(original, edited)
            XCTAssertEqual(Set([original, edited]).count, 2)
            let legacy = Data(#"{"extensionID":"\#(id)","codec":0,"blockBytes":4096}"#.utf8)
            let decoded = try JSONDecoder().decode(StoragePolicy.self, from: legacy)
            XCTAssertEqual(decoded, automatic)
            XCTAssertNil(decoded.deduplicateOverride)
        }
    }

    func testOptionalBooleansSurviveBothDocumentAndCodableRoundTrips() throws {
        for (id, standard) in profiles {
            for setting: Bool? in [nil, false, true] {
                let choice = policy(id, setting)
                let rules = StorageRules(rules: [StorageRule(folder: nil, patterns: ["bin"], policy: choice)])
                let bytes = try rules.document()
                let object = try XCTUnwrap(JSONSerialization.jsonObject(with: bytes) as? [String: Any])
                let entries = try XCTUnwrap(object["rules"] as? [[String: Any]])
                let row = try XCTUnwrap(entries.first)
                XCTAssertEqual(row.keys.contains("deduplicate"), setting != nil)
                XCTAssertEqual(row["deduplicate"] as? Bool, setting)
                let imported = try StorageRules(document: bytes)
                XCTAssertEqual(try imported.document(), bytes)
                let decoded = try JSONDecoder().decode(StorageRules.self, from: JSONEncoder().encode(rules))
                for copy in [imported, decoded] {
                    XCTAssertEqual(copy, rules)
                    let match = try XCTUnwrap(copy.resolve(file("bin"), enabled: [id]))
                    XCTAssertEqual(match.deduplicate, setting ?? standard)
                    XCTAssertEqual(match.deduplicateOverride, setting)
                    XCTAssertEqual(match.key, choice.key)
                }
            }
        }
    }

    func testOnlyRealBooleansOnVolumeRulesAreAccepted() throws {
        let fields = #""action":"volume","patterns":["bin"],"extension":"rust","codec":"raw","blockKiB":4"#
        let old = try StorageRules(document: document("{\(fields)}"))
        let automatic = try XCTUnwrap(old.resolve(file("bin"), enabled: ["rust"]))
        XCTAssertTrue(automatic.deduplicate)
        XCTAssertNil(automatic.deduplicateOverride)
        for value in ["0", "1", "1.0", "-1", "null", #""true""#, #""false""#, "[]", "{}"] {
            let row = "{\(fields),\"deduplicate\":\(value)}"
            XCTAssertThrowsError(try StorageRules(document: document(row)), row)
        }
        for value in ["true", "false", "null"] {
            let row = #"{"action":"native","patterns":["bin"],"deduplicate":\#(value)}"#
            XCTAssertThrowsError(try StorageRules(document: document(row)), row)
        }
        for extra in [#""deduplicate":true,"deduplicate":false"#, #""defaultSharing":false"#] {
            XCTAssertThrowsError(try StorageRules(document: document("{\(fields),\(extra)}")))
        }
    }

    func testCustomRegistrySuppliesDefaultsForRulesAndFallbacks() throws {
        struct Profile: StorageExtension {
            let id: String
            let sharesBlocks: Bool
            let title = "Test profile"
            let detail = "Test"
            let symbol = "doc"
            let codec = Codec.raw
            let blockBytes = 4096
            func matches(_ path: FilePath) -> Bool { path.suffix == "fallback" }
        }
        for (id, standard) in [("extra", true), ("builds", false)] {
            let registry = Registry([Profile(id: id, sharesBlocks: standard)])
            let rules = StorageRules(rules: [
                StorageRule(folder: nil, patterns: ["automatic"], policy: policy(id)),
                StorageRule(folder: nil, patterns: ["explicit"], policy: policy(id, !standard)),
            ])
            let match = try rules.matcher(enabled: [id], registry: registry)
            let automatic = try XCTUnwrap(match(file("automatic")))
            let explicit = try XCTUnwrap(match(file("explicit")))
            XCTAssertEqual(match(file("fallback")), automatic)
            XCTAssertEqual(automatic.deduplicate, standard)
            XCTAssertEqual(automatic.key, "\(id)-raw-4096")
            XCTAssertNil(automatic.deduplicateOverride)
            XCTAssertEqual(explicit.deduplicate, !standard)
            XCTAssertEqual(explicit.key, automatic.key + (standard ? "-separate" : "-shared"))
            let validated = try rules.validated(registry: registry)
            let restored = try JSONDecoder().decode(StorageRules.self, from: JSONEncoder().encode(validated))
            XCTAssertEqual(restored, validated)
            XCTAssertEqual(restored.rules.first?.policy?.key, automatic.key)
            let other = Registry([Profile(id: id, sharesBlocks: !standard)])
            let rebound = try restored.matcher(enabled: [id], registry: other)
            XCTAssertEqual(rebound(file("automatic"))?.deduplicate, !standard)
            XCTAssertEqual(rebound(file("explicit"))?.deduplicateOverride, !standard)
        }
    }

    func testPreviewSeparatesSharingModesAndRejectsMixedCopy() throws {
        let files = FileManager.default
        let root = files.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try files.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? files.removeItem(at: root) }
        let block = Data(repeating: 45, count: 4096)
        for name in ["a.auto", "b.same", "c.other", "d.other"] {
            try (block + block + Data(count: block.count)).write(to: root.appendingPathComponent(name))
        }
        for (id, standard) in profiles {
            let rules = StorageRules(rules: [
                StorageRule(folder: nil, patterns: ["auto"], policy: policy(id)),
                StorageRule(folder: nil, patterns: ["same"], policy: policy(id, standard)),
                StorageRule(folder: nil, patterns: ["other"], policy: policy(id, !standard)),
            ])
            let report = try Inspector(rules: rules).inspect(root, enabled: [id], collectManifest: true)
            let shared = policy(id, true)
            let separate = policy(id, false)
            XCTAssertEqual(Set(report.policies.keys), [shared.key, separate.key])
            XCTAssertEqual(report.policies[shared.key]?.files, 2)
            XCTAssertEqual(report.policies[shared.key]?.payload, 4096)
            XCTAssertEqual(report.policies[shared.key]?.repeated, 3 * 4096)
            XCTAssertEqual(report.policies[separate.key]?.files, 2)
            XCTAssertEqual(report.policies[separate.key]?.payload, 4 * 4096)
            XCTAssertEqual(report.policies[separate.key]?.repeated, 0)
            XCTAssertEqual(report.extensions[id]?.logical, 12 * 4096)
            XCTAssertEqual(report.extensions[id]?.payload, 5 * 4096)
            XCTAssertEqual(report.extensions[id]?.repeated, 3 * 4096)
            XCTAssertEqual(report.policyDetails[shared.key]?.deduplicateOverride, true)
            XCTAssertEqual(report.policyDetails[separate.key]?.deduplicateOverride, false)
            XCTAssertEqual(report.manifest.filter { $0.policy == shared }.count, 2)
            XCTAssertEqual(report.manifest.filter { $0.policy == separate }.count, 2)
            let restored = try JSONDecoder().decode(Report.self, from: JSONEncoder().encode(report))
            XCTAssertEqual(restored.policyDetails, report.policyDetails)
            XCTAssertEqual(restored.policies, report.policies)
            XCTAssertThrowsError(try VerifiedCopy.copy(from: root, files: report.manifest,
                                                        toDirectoryFD: -1, name: "mixed")) { error in
                XCTAssertTrue(error.localizedDescription.contains("one storage policy"))
            }
            XCTAssertThrowsError(try CodecComparison.compare(source: root, files: report.manifest, blockBytes: 4096))
        }
    }

    func testBuildPlacementPreservesTheRuleSharingChoice() throws {
        for id in ["builds", "go", "rust"] {
            let separate = policy(id, false)
            let rules = StorageRules(rules: [StorageRule(folder: nil, patterns: ["bin"], policy: separate)])
            let saved: [String: Any] = [
                BuildPlacement.Preference.enabled: id,
                BuildPlacement.Preference.stores: ["/volume"],
                BuildPlacement.Preference.rules: try rules.document()
            ]
            XCTAssertEqual(try BuildPlacement(artifact: file("bin"), saved: saved).policy, separate)
            XCTAssertEqual(try BuildPlacement(artifact: file("bin"), rules: rules, stores: ["/volume"]).policy, separate)
        }
    }
}
