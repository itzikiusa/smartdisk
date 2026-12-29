import Builds
import SmartDiskKit

public struct GoCaches: StorageExtension {
    public init() {}
    public let id = "go"
    public let title = "Go caches"
    public let detail = "Go build cache and downloaded modules under pkg/mod"
    public let symbol = "shippingbox.circle"
    public let codec = Codec.lzbitmap
    public let volumeID: UInt32? = 4
    public let blockBytes = 64 * 1024
    public let sharesBlocks = true

    public func matches(_ path: FilePath) -> Bool {
        // Suffixes such as .a occur in other toolchains. Go source in a
        // regular checkout belongs to Development unless a rule says otherwise.
        !path.isCargoSetting && path.inGoCache
    }
}
