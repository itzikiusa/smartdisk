import AppKit
import SwiftUI

/// Choose a directory and a name separately so a save panel can never offer Replace.
@MainActor
struct ExportImageView: View {
    @Environment(\.dismiss) private var dismiss
    let volume: VolumeStatus
    let onExport: @MainActor (URL) -> Void
    @State private var folder: URL?
    @State private var name: String

    init(volume: VolumeStatus, onExport: @escaping @MainActor (URL) -> Void) {
        self.volume = volume
        self.onExport = onExport
        let base = URL(fileURLWithPath: volume.path).lastPathComponent
        _name = State(initialValue: VolumeLocation.validName(base) ? base : "Recovery")
    }

    private var base: String {
        name.lowercased().hasSuffix(".raw") ? String(name.dropLast(4)) : name
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Label("Export recovery image", systemImage: "square.and.arrow.up").font(.title2.bold())
            Text("SmartDisk verifies the stored blocks and saves a separate, uncompressed APFS image. It can take up to \(volume.capacityBytes >> 30) GiB.")
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                TextField("Image name", text: $name).textFieldStyle(.roundedBorder)
                if !name.lowercased().hasSuffix(".raw") { Text(".raw").foregroundStyle(.secondary) }
            }
            if !VolumeLocation.validName(base) {
                Text("Use a short name without a leading dot, slashes, colons or extra spaces.")
                    .font(.callout).foregroundStyle(.red)
            }
            HStack {
                Image(systemName: "folder").foregroundStyle(.secondary)
                Text(folder?.path ?? "Choose a destination")
                    .lineLimit(1).truncationMode(.middle).help(folder?.path ?? "")
                    .frame(maxWidth: .infinity, alignment: .leading)
                Button("Choose folder…", action: chooseFolder)
            }
            Text("Choose a new file on a local APFS disk outside this volume’s storage folder. Existing files stay untouched.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Export") {
                    guard let folder, VolumeLocation.validName(base) else { return }
                    let image = folder.appendingPathComponent(base + ".raw", isDirectory: false)
                    dismiss()
                    onExport(image)
                }
                .keyboardShortcut(.defaultAction)
                .disabled(folder == nil || !VolumeLocation.validName(base))
            }
        }
        .padding(24).frame(width: 490)
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.title = "Choose an export folder"
        panel.prompt = "Choose"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        if let folder { panel.directoryURL = folder }
        if panel.runModal() == .OK { folder = panel.url }
    }
}
