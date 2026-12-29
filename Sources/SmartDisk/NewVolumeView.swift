import AppKit
import SmartDiskKit
import SwiftUI

@MainActor
struct NewVolumeView: View {
    let library: VolumeLibrary
    @Binding var preference: String
    @State private var extensionID: String
    @State private var editedName: String?
    @State private var folder = VolumeLocation.home
    @State private var size = 32

    init(library: VolumeLibrary, preference: Binding<String>) {
        self.library = library
        self._preference = preference
        let enabled = SmartDiskExtensions.enabled(in: preference.wrappedValue)
        let suggested = SmartDiskExtensions.all.first { enabled.contains($0.id) }
            ?? SmartDiskExtensions.all.first
        self._extensionID = State(initialValue: suggested?.id ?? "")
    }

    private var choice: (any StorageExtension)? {
        SmartDiskExtensions.all.first { $0.id == extensionID }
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
        VStack(alignment: .leading, spacing: 20) {
            HStack(spacing: 12) {
                Image(systemName: "externaldrive.badge.plus")
                    .font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text("New volume").font(.title2.bold())
                    Text("One extension applies to every file in this new volume. Existing files stay in place.")
                        .foregroundStyle(.secondary)
                }
            }

            Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 18) {
                GridRow(alignment: .firstTextBaseline) {
                    Text("Extension").gridColumnAlignment(.trailing)
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Picker("Extension", selection: $extensionID) {
                                ForEach(SmartDiskExtensions.all, id: \.id) { ext in
                                    Label(ext.title, systemImage: ext.symbol).tag(ext.id)
                                }
                            }
                            .labelsHidden()
                            .frame(maxWidth: 368, alignment: .leading)
                            Toggle("Enabled", isOn: isEnabled).toggleStyle(.switch).controlSize(.small)
                                .help("Use this extension for previews and new volumes")
                        }
                        Text(choice?.detail ?? "").font(.callout).foregroundStyle(.secondary)
                    }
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
                        Picker("Capacity", selection: $size) {
                            ForEach(VolumeLocation.sizes, id: \.self) { value in Text("\(value) GiB").tag(value) }
                        }
                        .labelsHidden().pickerStyle(.segmented)
                        Text("The storage disk can fill before this limit. Space is allocated as you write.")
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
                    library.create(in: folder, name: name, extensionID: extensionID, gib: size)
                }
                .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                .disabled(choice == nil || !valid || !isEnabled.wrappedValue)
            }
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
