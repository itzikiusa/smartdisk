import Foundation
import Darwin
import VolumeSupport

let usage = "This probe takes no command-line options."

/// Only accept an ordinary attach and a non-forced eject addressed to the
/// captured device. No subprocess is ever created for either operation.
enum DiskTool {
    @discardableResult
    static func run(_ args: [String]) throws -> Data {
        if args.count == 6 && args.starts(with: ["image", "attach", "--nobrowse", "--mountPoint"]) {
            try check(test_disk(1), "Simulated attach")
        } else if args.count == 2 && args[0] == "eject" && args[1].hasPrefix("/dev/disk") {
            try check(test_disk(0), "Simulated eject")
        } else {
            fatalError("Unexpected Disk Utility request")
        }
        return Data()
    }
}

let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
guard let fixture = getenv("SMARTDISK_TEST_FIXTURE"), root.path == String(cString: fixture),
      root.path.hasPrefix("/private/tmp/smartdisk-ejection-") else { exit(90) }
do {
    try Service(Workspace(root)).run()
} catch {
    FileHandle.standardError.write(Data(error.localizedDescription.utf8))
    exit(91)
}
