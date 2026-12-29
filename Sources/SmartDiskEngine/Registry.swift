import Foundation
import SmartDiskKit
import Development
import Builds
import Databases

public struct Registry: Sendable {
    public static let standard = Registry([Databases(), Builds(), Development()])
    public let extensions: [any StorageExtension]

    public init(_ extensions: [any StorageExtension]) {
        precondition(Set(extensions.map(\.id)).count == extensions.count, "Extension IDs must be unique")
        let identifiers = extensions.compactMap(\.volumeID)
        precondition(!identifiers.contains(0) && Set(identifiers).count == identifiers.count,
                     "Persistent extension numbers must be unique and nonzero")
        precondition(extensions.allSatisfy { (4096...Codec.blockSize).contains($0.blockBytes)
            && $0.blockBytes.nonzeroBitCount == 1 }, "Invalid block size")
        self.extensions = extensions
    }

    /// Resolve ownership before filtering. Disabling builds must never send vendored .rs files
    /// through the development extension, even when a dependency cache is the selected root.
    public func owner(of file: URL, enabled: Set<String>) -> (any StorageExtension)? {
        let path = FilePath(file)
        guard let match = extensions.first(where: { $0.matches(path) }), enabled.contains(match.id) else {
            return nil
        }
        return match
    }
}
