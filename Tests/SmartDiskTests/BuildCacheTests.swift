import Foundation
import SmartDiskEngine
import SmartDiskKit
import XCTest

final class BuildCacheTests: XCTestCase {
    private func plan(_ profile: String, _ flags: [String] = [], root: String = "/Projects/Project A") throws -> [String: String] {
        try BuildCaches(flags[...]).directories(profile: profile, project: root)
    }

    func testLegacyProfilesAreUnchanged() throws {
        for id in ["development", "databases", "custom"] {
            XCTAssertEqual(try plan(id), [:])
        }
        var bothBuilds = try plan("rust")
        bothBuilds["GOCACHE"] = "go-build"
        XCTAssertEqual(try plan("builds"), bothBuilds)
        XCTAssertNil(bothBuilds["CARGO_HOME"])
        XCTAssertNil(bothBuilds["GOMODCACHE"])
    }

    func testGoCachesCanBeSelectedIndependentlyOrSharedAcrossProjects() throws {
        let build = ["GOCACHE": "go-build"]
        let modules = ["GOMODCACHE": "go/pkg/mod"]
        let combined = build.merging(modules) { first, _ in first }
        XCTAssertEqual(try plan("go"), combined)
        for profile in ["go", "builds"] {
            for (scope, expected) in [("modules", modules), ("build", build), ("both", combined)] {
                let flags = ["--go-caches", scope]
                XCTAssertEqual(try BuildCaches(flags[...]).language, "go")
                XCTAssertEqual(try plan(profile, flags), expected)
                XCTAssertEqual(try plan(profile, flags, root: "/Projects/Project B"), expected)
            }
        }
    }

    func testRustCachesShareOnlyTheExplicitCargoHome() throws {
        let build = try plan("rust")
        XCTAssertEqual(Set(build.keys), ["CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"])
        let home = ["CARGO_HOME": "cargo-home"]
        for profile in ["rust", "builds"] {
            let other = "/Projects/Project B"
            XCTAssertEqual(try plan(profile, ["--rust-caches", "home"]), home)
            XCTAssertEqual(try plan(profile, ["--rust-caches", "home"], root: other), home)
            XCTAssertEqual(try plan(profile, ["--rust-caches", "build"]), build)
            let flags = ["--rust-caches", "both"]
            XCTAssertEqual(try BuildCaches(flags[...]).language, "rust")
            let a = try plan(profile, flags)
            let b = try plan(profile, flags, root: other)
            XCTAssertEqual(a, build.merging(home) { first, _ in first })
            XCTAssertEqual(a["CARGO_HOME"], b["CARGO_HOME"])
            for field in build.keys {
                XCTAssertNotEqual(a[field], b[field])
                XCTAssertTrue(try XCTUnwrap(a[field]).hasPrefix("cargo/"))
                XCTAssertFalse(try XCTUnwrap(a[field]).contains("Project"))
            }
        }
    }

    func testUnsupportedScopesAndLanguageMismatchesAreRejected() throws {
        for flags in [["--go-caches"], ["--rust-caches", "modules"], ["--go-caches", "home"],
                      ["--other", "both"], ["--go-caches", "BOTH"], ["build"], ["--rust-caches", "build", "both"],
                      ["--go-caches", "build", "--rust-caches", "both"], ["--go-caches", "build", "--go-caches", "build"]] {
            XCTAssertThrowsError(try plan("builds", flags))
        }
        for profile in ["go", "rust", "development", "databases"] {
            let wrong = profile == "go" ? "--rust-caches" : "--go-caches"
            XCTAssertThrowsError(try plan(profile, [wrong, "both"]))
        }
    }

    func testPayloadSharingHasIndependentCountsAndDoesNotCountHoles() throws {
        for (slots, objects, full, stored) in [(0, 0, 0, 0), (5, 5, 1045, 1045), (10, 3, 4000, 1100)] {
            let item = try BlockSharing(slots: UInt64(slots), objects: UInt64(objects),
                                        storedBytes: UInt64(stored), unsharedBytes: UInt64(full))
            let encoded = try JSONEncoder().encode(item)
            XCTAssertEqual(try JSONDecoder().decode(BlockSharing.self, from: encoded), item)
            XCTAssertEqual(item.savedBytes, UInt64(full - stored))
            XCTAssertEqual(item.sharedSlots, UInt64(slots - objects))
        }
        for (slots, objects, full, stored) in [(2, 3, 1, 2), (0, 0, 5, 5), (1, 0, 3, 0), (1, 1, 42, 3),
                                              (8, 4, 4, 2), (2, 1, 10, 11), (3, 1, 11, 10), (3, 1, 12, 12)] {
            let item = ["slots": slots, "objects": objects, "stored_bytes": stored, "unshared_bytes": full]
            let bad = try JSONEncoder().encode(item)
            XCTAssertThrowsError(try JSONDecoder().decode(BlockSharing.self, from: bad))
        }
    }
}
