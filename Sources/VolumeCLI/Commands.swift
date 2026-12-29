import Foundation
import Darwin
import ImageStore
import VolumeSupport
import LocalTransport
import SmartDiskEngine

struct Problem: LocalizedError {
    let message: String
    init(_ text: String) { message = text }
    var errorDescription: String? { message }
}

func check(_ code: Int32, _ operation: String) throws {
    guard code == 0 else { throw Problem("\(operation) failed (\(String(cString: strerror(code)))).") }
}

func checkedDescriptor(_ descriptor: Int32, _ operation: String) throws -> Int32 {
    if descriptor < 0 { try check(errno == 0 ? EIO : errno, operation) }
    return descriptor
}

enum DiskTool {
    @discardableResult
    static func run(_ args: [String]) throws -> Data {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/sbin/diskutil")
        process.arguments = args
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        process.standardInput = FileHandle.nullDevice
        try process.run()
        let response = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        if process.terminationStatus != 0 {
            let detail = String(decoding: response.prefix(2048), as: UTF8.self)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            throw Problem("Disk Utility failed. " + detail)
        }
        return response
    }
}
