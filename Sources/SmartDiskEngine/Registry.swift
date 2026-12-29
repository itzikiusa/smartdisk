import Foundation
import SmartDiskKit
import Development
import Builds
import Databases
import GoCaches
import RustCaches

public struct Registry: Sendable {
    public static let standard = Registry([Databases(), GoCaches(), RustCaches(), Builds(), Development()])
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

    /// The language caches specialize Builds only when enabled. All other
    /// owners claim their files before filtering, so disabling Builds cannot
    /// reclassify a vendored .rs or .go file as ordinary source.
    public func owner(of file: URL, enabled: Set<String>) -> (any StorageExtension)? {
        let path = FilePath(file)
        // Cargo credentials must not fall through to the generic .toml matcher.
        // Ordinary Cargo configuration retains its original classification.
        if path.isCargoCredential { return nil }
        for candidate in extensions {
            let selected = enabled.contains(candidate.id)
            if !selected && (candidate.id == "go" || candidate.id == "rust") { continue }
            if candidate.matches(path) { return selected ? candidate : nil }
        }
        return nil
    }
}
