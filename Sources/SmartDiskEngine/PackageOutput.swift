import Darwin
import Foundation

/// Cargo on APFS may republish a full clone on a cache hit. Keep both file
/// identities across commands. Never ask Cargo to reuse a changed output.
struct PackageOutput: Codable, Equatable {
    struct Stamp: Codable, Equatable {
        let inode: UInt64
        let bytes: Int64
        let changeSeconds: Int
        let changeNanos: Int
        let mode: UInt16
        let links: UInt16

        init(_ s: stat) {
            inode = s.st_ino
            bytes = s.st_size
            changeSeconds = s.st_ctimespec.tv_sec
            changeNanos = s.st_ctimespec.tv_nsec
            mode = s.st_mode
            links = s.st_nlink
        }
    }

    let target: Stamp
    let unit: Stamp?
    let unitPath: String?

    // Darwin ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_FILEID, ATTR_CMNEXT_CLONEID.
    // Compare the returned device-local data stream IDs. Files sharing the
    // same data can still have different preallocated space beyond EOF.
    private static func streamID(_ fd: Int32, _ file: Stamp) -> UInt64? {
        var request = attrlist()
        request.bitmapcount = 5
        request.commonattr = 0x82000000
        request.forkattr = 0x100
        var words = [UInt32](repeating: 0, count: 10)
        let code = words.withUnsafeMutableBytes { buffer in
            fgetattrlist(fd, &request, buffer.baseAddress!, buffer.count, 0x20)
        }
        guard code == 0, words[0] == 40, words[1] == request.commonattr, words[5] == request.forkattr,
              UInt64(words[6]) | UInt64(words[7]) << 32 == file.inode else { return nil }
        let stream = UInt64(words[8]) | UInt64(words[9]) << 32
        return stream == 0 ? nil : stream
    }

    /// The caller validates both paths on the same host device. Use the fast
    /// path only for a single inode or a positive full-clone identification.
    func verify(publicPath: String) throws {
        guard let unit, let unitPath, target.bytes == unit.bytes else { throw PackageFiles.changed }
        func openFile(_ path: String, _ stamp: Stamp) throws -> FileHandle {
            let fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW_ANY | O_NONBLOCK)
            var info = stat()
            guard fd >= 0, fstat(fd, &info) == 0, Stamp(info) == stamp else {
                if fd >= 0 { close(fd) }
                throw PackageFiles.changed
            }
            return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        }
        let first = try openFile(unitPath, unit)
        defer { try? first.close() }
        let second = try openFile(publicPath, target)
        defer { try? second.close() }
        if unit.inode == target.inode { return }
        if let id = Self.streamID(first.fileDescriptor, unit), id == Self.streamID(second.fileDescriptor, target) {
            return
        }
        var bytes = 0
        while let chunk = try first.read(upToCount: 1024 * 1024), !chunk.isEmpty {
            guard try second.read(upToCount: chunk.count) == chunk else { throw PackageFiles.changed }
            bytes += chunk.count
        }
        guard bytes == unit.bytes, try second.read(upToCount: 1)?.isEmpty != false else { throw PackageFiles.changed }
    }
}
