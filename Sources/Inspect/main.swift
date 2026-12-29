import Foundation
import SmartDiskEngine

let args = Array(CommandLine.arguments.dropFirst())
let ids = Registry.standard.extensions.map(\.id).sorted()
guard args.count >= 2, Set(args.dropFirst()).isSubset(of: ids) else {
    print("Usage: smartdisk-inspect FOLDER EXTENSION [EXTENSION ...]\nAvailable: \(ids.joined(separator: ", "))")
    exit(args == ["--help"] ? 0 : 2)
}
do {
    let report = try Inspector().inspect(URL(fileURLWithPath: args[0]), enabled: Set(args.dropFirst()))
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    print(String(decoding: try encoder.encode(report), as: UTF8.self))
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
