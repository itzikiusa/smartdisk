import AppKit
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

@MainActor
struct NewVolumeView: View {
    let library: VolumeLibrary
    @Binding var preference: String
    @State private var settings: VolumeCreation
    @State private var editedName: String?
    @State private var folder = VolumeLocation.home
    @State private var selectedSize: Int?

    private var extensionID: String { settings.extensionID }
    private var size: Int { selectedSize ?? VolumeLocation.suggestedSize(for: extensionID) }

    init(library: VolumeLibrary, preference: Binding<String>, preset: StoragePolicy? = nil) {
        self.library = library
        self._preference = preference
        self._settings = State(initialValue: VolumeCreation(preference: preference.wrappedValue, preset: preset))
    }

    private var isEnabled: Binding<Bool> {
        Binding(get: { SmartDiskExtensions.enabled(in: preference).contains(extensionID) },
                set: { preference = SmartDiskExtensions.changing(preference, id: extensionID, to: $0) })
    }

    private var name: String {
        if let editedName { return editedName }
        let base = extensionID.capitalized
        let saved = Set(library.locations)
        var candidate = base
        var index = 1
        while saved.contains(folder.appendingPathComponent(candidate).path) {
            index += 1
            candidate = "\(base) \(index)"
        }
        return candidate
    }
    private var valid: Bool { VolumeLocation.validName(name) }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 12) {
                Image(systemName: "externaldrive.badge.plus")
                    .font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text("New volume").font(.title2.bold())
                    Text("These settings stay fixed for the entire volume. Existing files stay in place.")
                        .foregroundStyle(.secondary)
                }
            }

            Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 12) {
                GridRow(alignment: .firstTextBaseline) {
                    Text("Extension").gridColumnAlignment(.trailing)
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Picker("Extension", selection: $settings.extensionID) {
                                ForEach(SmartDiskExtensions.all.filter { $0.volumeID != nil }, id: \.id) { ext in
                                    Label(ext.title, systemImage: ext.symbol).tag(ext.id)
                                }
                                if settings.choice == nil {
                                    Text("Unavailable extension").tag(extensionID).disabled(true)
                                }
                            }
                            .labelsHidden()
                            .frame(maxWidth: 368, alignment: .leading)
                            Toggle("Enabled", isOn: isEnabled).toggleStyle(.switch).controlSize(.small)
                                .disabled(settings.choice == nil)
                                .help("Use this extension for previews and new volumes")
                        }
                        Text(settings.choice?.detail ?? "Choose an extension that supports volumes.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                }
                GridRow(alignment: .firstTextBaseline) {
                    Text("Codec")
                    compressionSettings
                }
                GridRow(alignment: .firstTextBaseline) {
                    Text("Deduplication")
                    DeduplicationPicker(selection: $settings.deduplicate, defaultValue: settings.choice?.sharesBlocks)
                }
                GridRow(alignment: .firstTextBaseline) {
                    Text("Name")
                    VStack(alignment: .leading, spacing: 5) {
                        TextField("Name", text: Binding(get: { name }, set: { editedName = $0 }))
                            .labelsHidden().textFieldStyle(.roundedBorder)
                        if !valid {
                            Text("Use a short folder name without a leading dot, slashes, colons or extra spaces.")
                                .font(.callout).foregroundStyle(.red)
                        }
                    }
                }
                GridRow {
                    Text("Save in")
                    HStack {
                        Image(systemName: "folder").foregroundStyle(.secondary)
                        Text((folder.path as NSString).abbreviatingWithTildeInPath)
                            .lineLimit(1).truncationMode(.middle).help(folder.path)
                        Spacer(minLength: 0)
                        Button("Choose…", action: chooseFolder)
                    }
                }
                GridRow(alignment: .firstTextBaseline) {
                    Text("Capacity")
                    VStack(alignment: .leading, spacing: 8) {
                        Picker("Capacity", selection: Binding(get: { size }, set: { selectedSize = $0 })) {
                            ForEach(VolumeLocation.sizes, id: \.self) { value in Text("\(value) GiB").tag(value) }
                        }
                        .labelsHidden().pickerStyle(.segmented)
                        Text("Space is allocated as you write. If the storage disk fills first, writes can fail.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                }
            }
            .padding(18)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(.background, in: RoundedRectangle(cornerRadius: 12))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(.separator, lineWidth: 0.5))

            Label {
                Text("Experimental storage. Start with disposable data and keep backups elsewhere.")
                    .fixedSize(horizontal: false, vertical: true)
            } icon: { Image(systemName: "exclamationmark.triangle").foregroundStyle(.orange) }
            Divider()
            HStack {
                if !isEnabled.wrappedValue {
                    Text("Enable the selected extension to create a volume.").foregroundStyle(.secondary)
                } else if valid {
                    Text("New folder \(name)").foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                }
                Spacer()
                Button("Create and mount") {
                    library.create(in: folder, name: name, extensionID: extensionID, gib: size,
                                   codec: settings.codec, blockKiB: settings.blockKiB,
                                   deduplicate: settings.deduplicate)
                }
                .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                .disabled(!settings.supported || !valid || !isEnabled.wrappedValue)
            }
        }
    }

    private var compressionSettings: some View {
        let automaticCodec = settings.choice.map { "Automatic · \($0.codec.title)" } ?? "Automatic"
        let automaticBlock = settings.choice.map { "Automatic · \($0.blockBytes / 1024) KiB" } ?? "Automatic"
        return VStack(alignment: .leading, spacing: 7) {
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                Picker("Codec", selection: $settings.codec) {
                    Text(automaticCodec).tag(nil as Codec?)
                    ForEach(Codec.available, id: \.self) { codec in
                        Text(codec.title).tag(Optional(codec))
                    }
                    if let codec = settings.codec, !codec.isAvailable {
                        Text(codec.title).tag(Optional(codec)).disabled(true)
                    }
                }
                .labelsHidden().frame(maxWidth: 205)
                Text("Block size")
                Picker("Block size", selection: $settings.blockKiB) {
                    Text(automaticBlock).tag(nil as Int?)
                    ForEach(VolumeCreation.blockSizesKiB, id: \.self) { kib in
                        Text("\(kib) KiB").tag(Optional(kib))
                    }
                    if let kib = settings.blockKiB, !VolumeCreation.blockSizesKiB.contains(kib) {
                        Text("Invalid block size").tag(Optional(kib)).disabled(true)
                    }
                }
                .labelsHidden().frame(maxWidth: 205)
            }
            VStack(alignment: .leading, spacing: 3) {
                if !settings.supported {
                    Text("These settings are unavailable on this Mac. Choose supported values or Automatic.")
                        .foregroundStyle(.red)
                } else if let codec = settings.effectiveCodec {
                    Text(codec.detail)
                    if codec == .raw {
                        Text("Smaller blocks reduce work for small edits. Larger blocks use fewer index entries.")
                        Text("SmartDisk skips all-zero blocks and stores other blocks uncompressed.")
                    } else {
                        Text("Smaller blocks reduce work for small edits. Larger blocks may compress better.")
                        Text("SmartDisk skips all-zero blocks. Blocks that don’t shrink stay uncompressed.")
                    }
                }
            }
            .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }

    private func chooseFolder() {
        let picker = NSOpenPanel()
        picker.canChooseFiles = false
        picker.canChooseDirectories = true
        picker.canCreateDirectories = true
        picker.title = "Choose storage location"
        picker.prompt = "Choose"
        picker.message = "SmartDisk will create a new folder inside this location."
        if FileManager.default.fileExists(atPath: folder.path) { picker.directoryURL = folder }
        if picker.runModal() == .OK, let url = picker.url { folder = url }
    }
}
