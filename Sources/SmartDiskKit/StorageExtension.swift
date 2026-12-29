import Foundation

/// Pure matching rules. Only the engine opens content, after checking the user's selection.
public protocol StorageExtension: Sendable {
    var id: String { get }
    var title: String { get }
    var detail: String { get }
    var symbol: String { get }
    var codec: Codec { get }
    var sharesBlocks: Bool { get }
    func matches(_ path: FilePath) -> Bool
}

public extension StorageExtension {
    var sharesBlocks: Bool { false }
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
