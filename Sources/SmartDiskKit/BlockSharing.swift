import Foundation

/// Count encoded payload bytes on a verified image. An APFS extent may
/// already be shared before it reaches the block store. Holes have no slot.
public struct BlockSharing: Codable, Equatable, Sendable {
    public let slots: UInt64
    public let objects: UInt64
    public let storedBytes: UInt64
    public let unsharedBytes: UInt64

    public var savedBytes: UInt64 { unsharedBytes - storedBytes }
    public var sharedSlots: UInt64 { slots - objects }

    public init(slots: UInt64, objects: UInt64, storedBytes: UInt64, unsharedBytes: UInt64) throws {
        guard objects <= slots, storedBytes <= unsharedBytes, unsharedBytes <= 1 << 44,
              (objects == 0) == (slots == 0), (objects == 0) == (storedBytes == 0),
              (objects == slots) == (storedBytes == unsharedBytes),
              storedBytes >= objects, unsharedBytes - storedBytes >= slots - objects else {
            throw CocoaError(.fileReadCorruptFile)
        }
        self.slots = slots
        self.objects = objects
        self.storedBytes = storedBytes
        self.unsharedBytes = unsharedBytes
    }

    private enum CodingKeys: String, CodingKey {
        case slots, objects
        case storedBytes = "stored_bytes"
        case unsharedBytes = "unshared_bytes"
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        try self.init(slots: c.decode(UInt64.self, forKey: .slots),
                      objects: c.decode(UInt64.self, forKey: .objects),
                      storedBytes: c.decode(UInt64.self, forKey: .storedBytes),
                      unsharedBytes: c.decode(UInt64.self, forKey: .unsharedBytes))
    }
}
