import Foundation

/// Pure matching rules for preview, with a stable policy for a dedicated volume.
/// Existing images keep the geometry and codec recorded when they were created.
public protocol StorageExtension: Sendable {
    var id: String { get }
    var title: String { get }
    var detail: String { get }
    var symbol: String { get }
    var codec: Codec { get }
    var sharesBlocks: Bool { get }
    var volumeID: UInt32? { get }
    var blockBytes: Int { get }
    func matches(_ path: FilePath) -> Bool
}

public extension StorageExtension {
    var sharesBlocks: Bool { false }
    var volumeID: UInt32? { nil } // Preview-only unless explicitly assigned.
    var blockBytes: Int { Codec.blockSize }
}

public struct FilePath: Sendable {
    public let folders: [String]
    public let name: String
    public let suffix: String

    public init(_ url: URL) {
        folders = url.deletingLastPathComponent().pathComponents.map { $0.lowercased() }
        name = url.lastPathComponent.lowercased()
        suffix = url.pathExtension.lowercased()
    }
}
