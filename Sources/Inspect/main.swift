import Foundation
import SmartDiskEngine

let ids = Registry.standard.extensions.map(\.id).sorted()

func usage(_ status: Int32) -> Never {
    print("""
    Usage: smartdisk-inspect [--rules FILE] FOLDER EXTENSION [EXTENSION ...]
    Available: \(ids.joined(separator: ", "))
    --rules reads a local SmartDisk JSON rules document for this scan.
    """)
    exit(status)
}

var args = Array(CommandLine.arguments.dropFirst())
if args == ["--help"] { usage(0) }
var rulesFile: URL?
if let option = args.firstIndex(of: "--rules") {
    let value = option + 1
    guard args.indices.contains(value), !args[value].isEmpty, !args[value].hasPrefix("--") else { usage(2) }
    rulesFile = URL(fileURLWithPath: args[value], isDirectory: false)
    args.removeSubrange(option...value)
}
guard args.count >= 2, !args.contains("--rules"), Set(args.dropFirst()).isSubset(of: ids) else { usage(2) }

do {
    let rules = try rulesFile.map { try StorageRules.readDocument(at: $0) } ?? StorageRules()
    let report = try Inspector(rules: rules).inspect(URL(fileURLWithPath: args[0]), enabled: Set(args.dropFirst()))
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    print(String(decoding: try encoder.encode(report), as: UTF8.self))
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
