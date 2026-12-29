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
