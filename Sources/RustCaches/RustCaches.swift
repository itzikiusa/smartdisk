import Builds
import SmartDiskKit

public struct RustCaches: StorageExtension {
    public init() {}
    public let id = "rust"
    public let title = "Rust caches"
    public let detail = "Cargo targets, registry downloads, Git checkouts and Rust artifacts"
    public let symbol = "hammer"
    public let codec = Codec.lzbitmap
    public let volumeID: UInt32? = 5
    public let blockBytes = 64 * 1024
    public let sharesBlocks = true

    public func matches(_ path: FilePath) -> Bool {
        !path.isCargoSetting && path.inRustCache
    }
}
