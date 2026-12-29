import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest
@testable import SmartDisk

final class LanguageCacheTests: XCTestCase {
    func testNativePackageUsesOnlyValidatedNamesAndASeparateCache() throws {
        for profile in ["rust", "builds"] {
            var plan = try XCTUnwrap(LanguageCachePlan(profile: profile, tool: .rust))
            plan.scope = .package
            XCTAssertEqual(plan.flags, "--rust-package-dir auto")
            XCTAssertFalse(plan.isolatesCargoHome)
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: false, package: "app-1"),
                           #"'helper' run '/Store' --rust-package-dir auto -- "$(rustup which cargo)" build --offline --locked --package app-1 --bin app-1 --jobs 4"#)
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: true, package: "app", binary: "app_cli"),
                           #"'helper' run-build --saved 'target/example.rlib' --rust-package-dir auto -- "$(rustup which cargo)" build --offline --locked --package app --bin app_cli --jobs 4"#)
            plan.nativeIncremental = true
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: true, package: "app", binary: "app_cli"),
                           #"'helper' run-build --saved 'target/example.rlib' --rust-package-dir auto -- "$(rustup which cargo)" rustc --offline --locked --package app --bin app_cli --jobs 4"#)
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: false, package: "app-1"),
                           #"'helper' run '/Store' --rust-package-dir auto -- "$(rustup which cargo)" rustc --offline --locked --package app-1 --bin app-1 --jobs 4"#)
            XCTAssertNil(plan.command(helper: "helper", store: "/Store", useRules: false))
            for bad in ["-bin", "a b", "$command", "a;ls", "$(echo)", "'quote", "a/b", "x\ny"] {
                XCTAssertNil(plan.command(helper: "helper", store: "/", useRules: false, package: bad))
                XCTAssertNil(plan.command(helper: "helper", store: "/", useRules: true, package: "test", binary: bad))
            }
            plan.scope = .build
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: false),
                           "'helper' run '/Store' --rust-caches build -- cargo build")
        }
        var go = try XCTUnwrap(LanguageCachePlan(profile: "go"))
        go.scope = .package
        XCTAssertEqual(go.scope, .both)
    }

    func testDedicatedVolumesUseTheLanguageDefaultsAndQuotePaths() throws {
        let go = try XCTUnwrap(LanguageCachePlan(profile: "go"))
        XCTAssertEqual(go.scope, .both)
        XCTAssertEqual(go.command(helper: "/My Tools/smartdisk-volume", store: "/Alice's/$(echo) & cache", useRules: false),
                       #"'/My Tools/smartdisk-volume' run '/Alice'\''s/$(echo) & cache' --go-caches both -- go build ./..."#)
        var rust = try XCTUnwrap(LanguageCachePlan(profile: "rust"))
        XCTAssertEqual(rust.scope, .build)
        XCTAssertFalse(rust.isolatesCargoHome)
        XCTAssertEqual(rust.command(helper: "helper", store: "/Store", useRules: false),
                       "'helper' run '/Store' --rust-caches build -- cargo build")
        rust.scope = .downloads
        XCTAssertTrue(rust.isolatesCargoHome)
        rust.scope = nil
        XCTAssertEqual(rust.flags, "--rust-caches build")
    }

    func testScopesMatchHelperAndArePlacedBeforeBuildCommand() throws {
        let cases: [(LanguageCachePlan.Tool, LanguageCachePlan.Scope, String, Set<String>)] = [
            (.go, .build, "build", ["GOCACHE"]),
            (.go, .downloads, "modules", ["GOMODCACHE"]),
            (.go, .both, "both", ["GOCACHE", "GOMODCACHE"]),
            (.rust, .build, "build", ["CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"]),
            (.rust, .downloads, "home", ["CARGO_HOME"]),
            (.rust, .both, "both", ["CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "CARGO_HOME"])
        ]
        for (tool, scope, value, keys) in cases {
            let artifact = tool == .go ? "go-build/example.a" : "target/example.rlib"
            let build = tool == .go ? "go build ./..." : "cargo build"
            let flags = "--\(tool.rawValue)-caches \(value)"
            for profile in ["builds", tool.rawValue] {
                var plan = try XCTUnwrap(LanguageCachePlan(profile: profile, tool: tool))
                plan.scope = scope
                XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: false),
                               "'helper' run '/Store' \(flags) -- \(build)")
                XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: true),
                               "'helper' run-build --saved '\(artifact)' \(flags) -- \(build)")
                let options = try XCTUnwrap(plan.flags).split(separator: " ").map(String.init)
                let directories = try BuildCaches(options[...]).directories(profile: profile, project: "/work")
                XCTAssertEqual(Set(directories.keys), keys)
                XCTAssertEqual(plan.isolatesCargoHome, keys.contains("CARGO_HOME"))
            }
        }
    }

    func testGenericBuildsPreserveDirectCommandAndScopeRuleSelectionToTheChosenTool() throws {
        for tool in LanguageCachePlan.Tool.allCases {
            let plan = try XCTUnwrap(LanguageCachePlan(profile: "builds", tool: tool))
            XCTAssertNil(plan.flags)
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: false),
                           "'helper' run '/Store' -- \(tool.command)")
            XCTAssertEqual(plan.command(helper: "helper", store: "/Store", useRules: true),
                           "'helper' run-build --saved '\(tool.artifact)' --\(tool.rawValue)-caches build -- \(tool.command)")
        }
        XCTAssertNil(LanguageCachePlan(profile: "go", tool: .rust))
        XCTAssertNil(LanguageCachePlan(profile: "rust", tool: .go))
        XCTAssertNil(LanguageCachePlan(profile: "databases"))
        XCTAssertNil(LanguageCachePlan(profile: "unknown"))
    }

    func testExamplesSelectMatchingVolumeWithoutEnablingIt() throws {
        let examples: [(StorageRuleDraft.Example, String)] = [(.go, "go"), (.rust, "rust")]
        for (example, id) in examples {
            let creation = VolumeCreation(preference: id)
            XCTAssertEqual(creation.extensionID, id)
            XCTAssertEqual(creation.choice?.sharesBlocks, true)
            XCTAssertNotNil(creation.choice?.volumeID)
            XCTAssertEqual(creation.effectiveCodec, .lzbitmap)
            XCTAssertEqual(creation.effectiveBlockKiB, 64)
            XCTAssertEqual(VolumeLocation.suggestedSize(for: id), 128)

            let draft = StorageRuleDraft(preference: "builds", example: example)
            let rules = try draft.applying(to: StorageRules())
            let plan = try XCTUnwrap(LanguageCachePlan(profile: id))
            let artifact = URL(fileURLWithPath: "/project/\(plan.tool.artifact)")
            XCTAssertEqual(draft.updatedPreference("builds"), "builds")
            XCTAssertNil(rules.resolve(artifact, enabled: ["builds"]))
            let placement = try BuildPlacement(artifact: artifact, rules: rules, stores: ["/Store"], language: id)
            XCTAssertEqual(placement.policy, StoragePolicy(extensionID: id, codec: .lzbitmap, blockBytes: 64 * 1024))
        }
    }

    func testArchiveWarningAppliesOnlyToAnUnscopedGoArchiveRule() {
        var draft = StorageRuleDraft(preference: "", example: .go)
        XCTAssertTrue(draft.warnAboutGlobalArchiveRule)
        draft.patterns = "go, *.A "
        XCTAssertTrue(draft.warnAboutGlobalArchiveRule)
        draft.folder = "/my-project"
        XCTAssertFalse(draft.warnAboutGlobalArchiveRule)
        draft.folder = nil
        draft.patterns = "go"
        XCTAssertFalse(draft.warnAboutGlobalArchiveRule)
    }

    func testEncodingFallbackCountsRequireAnErrorFreeMountedSession() throws {
        func status(_ updates: [String: Any] = [:]) throws -> VolumeStatus {
            let base: [String: Any] = [
                "id": "rust", "path": "/Store", "mountpoint": "/Store/Volume", "mounted": true,
                "capacity_bytes": 8_589_934_592, "physical_bytes": 16_384,
                "metrics": ["errors": 0, "encoding_fallbacks": 4]
            ]
            let data = try JSONSerialization.data(withJSONObject: base.merging(updates) { _, value in value })
            return try JSONDecoder().decode(VolumeStatus.self, from: data)
        }
        XCTAssertEqual(try status().originalBlockWrites, 4)
        XCTAssertNil(try status(["metrics": ["errors": 0]]).originalBlockWrites)
        XCTAssertNil(try status(["metrics": ["errors": 0, "encoding_fallbacks": 0]]).originalBlockWrites)
        XCTAssertNil(try status(["mounted": false]).originalBlockWrites)
        XCTAssertNil(try status(["cleanup_pending": true]).originalBlockWrites)
        XCTAssertNil(try status(["storage_error": "write failed"]).originalBlockWrites)
        let incomplete = try status(["metrics": ["errors": 1, "encoding_fallbacks": 2]])
        XCTAssertNil(incomplete.originalBlockWrites)
        XCTAssertFalse(incomplete.accessible)
        XCTAssertNotNil(incomplete.storageError)
        XCTAssertTrue(incomplete.needsEject)
    }

    func testOnlySuccessfulOfflineVerificationShowsBlockReuse() throws {
        let snapshot: [String: Any] = [
            "id": "rust", "path": "/Store", "mountpoint": "/Store/Volume", "mounted": false,
            "capacity_bytes": 8_589_934_592, "physical_bytes": 16_384, "shared_blocks": true,
            "sharing": ["slots": 9, "objects": 5, "stored_bytes": 5_000, "unshared_bytes": 9_000]
        ]
        func state(_ changes: [String: Any] = [:]) throws -> VolumeStatus {
            let data = try JSONSerialization.data(withJSONObject: snapshot.merging(changes) { _, updated in updated })
            return try JSONDecoder().decode(VolumeStatus.self, from: data)
        }
        let checked = try state()
        let sharing = try XCTUnwrap(checked.verifiedSharing(after: .passed))
        XCTAssertEqual(sharing.sharedSlots, 4)
        XCTAssertEqual(sharing.savedBytes, 4_000)
        XCTAssertNil(checked.verifiedSharing(after: nil))
        XCTAssertNil(checked.verifiedSharing(after: .failed))
        for key in ["mounted", "verification_required", "cleanup_pending"] {
            XCTAssertNil(try state([key: true]).verifiedSharing(after: .passed))
        }
        XCTAssertNil(try state(["storage_error": "failed"]).verifiedSharing(after: .passed))
        XCTAssertNil(try state(["shared_blocks": false]).verifiedSharing(after: .passed))
        XCTAssertNil(try state(["sharing": NSNull()]).verifiedSharing(after: .passed))
    }
}
