import AppKit
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

struct CopyGroup: Identifiable {
    let source: URL
    let policy: StoragePolicy
    let files: [InspectedFile]
    var id: String { policy.key }
}

/// Allow an explicit subset of a matched policy. Keep the selection in memory.
/// Integer offsets also distinguish paths with canonically equivalent spellings.
struct CopySelection {
    let group: CopyGroup
    private(set) var omitted = Set<Int>()
    private(set) var bytes: Int64
    var count: Int { group.files.count - omitted.count }

    init(_ group: CopyGroup) {
        self.group = group
        bytes = group.files.reduce(0) { $0 + $1.logicalBytes }
    }

    mutating func set(_ index: Int, selected: Bool) {
        if selected {
            if omitted.remove(index) != nil { bytes += group.files[index].logicalBytes }
        } else if omitted.insert(index).inserted {
            bytes -= group.files[index].logicalBytes
        }
    }

    mutating func set(_ indices: [Int], selected: Bool) {
        if indices.count == group.files.count {
            omitted = selected ? [] : Set(group.files.indices)
            bytes = selected ? group.files.reduce(0) { $0 + $1.logicalBytes } : 0
        } else {
            for index in indices { set(index, selected: selected) }
        }
    }

    var selected: [InspectedFile] {
        group.files.indices.compactMap { omitted.contains($0) ? nil : group.files[$0] }
    }
}

@MainActor
struct CopyPlanView: View {
    @Environment(\.dismiss) private var dismiss
    @State private var selection: CopySelection
    @State private var search = ""
    @State private var destination = ""
    @State private var name: String
    @State private var confirmed = false
    @State private var copied = 0
    @State private var task: Task<URL, Error>?
    @State private var folder: URL?
    @State private var failure: String?
    let locations: [String]

    init(group: CopyGroup, locations: [String]) {
        _selection = State(initialValue: CopySelection(group))
        _name = State(initialValue: "SmartDisk Copy \(UUID().uuidString.prefix(8))")
        self.locations = locations
    }

    private var visible: [Int] {
        let files = selection.group.files
        return files.indices.filter { search.isEmpty || files[$0].relativePath.localizedCaseInsensitiveContains(search) }
    }

    private var filtered: Bool { !search.isEmpty }
    private var busy: Bool { task != nil }
    private var policy: StoragePolicy { selection.group.policy }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Copy selected files").font(.title2.bold())
            Text(selection.group.source.path).truncationMode(.middle).lineLimit(1).foregroundStyle(.secondary)
                .help(selection.group.source.path)
            if let folder {
                Label("Verified \(selection.count) files and completed the volume checkpoint.", systemImage: "checkmark.circle")
                    .foregroundStyle(.green)
                Text(folder.path).textSelection(.enabled)
                Text("The originals still occupy space. Keep an independent backup.").foregroundStyle(.secondary)
                HStack {
                    Spacer()
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([folder]) }
                    Button("Done") { dismiss() }.keyboardShortcut(.defaultAction)
                }
            } else {
                if !busy { fileList }
                settings.disabled(busy)
                if let failure {
                    ScrollView {
                        Text(failure).textSelection(.enabled).foregroundStyle(.red).frame(maxWidth: .infinity, alignment: .leading)
                    }.frame(maxHeight: 55)
                }
                Divider()
                actions
            }
        }
        .padding(22).frame(width: 650, alignment: .leading)
        .interactiveDismissDisabled(busy)
        .onChange(of: selection.omitted) { confirmed = false }
        .onChange(of: destination) { confirmed = false }
    }

    private var fileList: some View {
        let matches = visible
        return VStack(spacing: 8) {
            HStack {
                TextField("Filter filenames", text: $search).textFieldStyle(.roundedBorder)
                Button(filtered ? "Select matches" : "Select all") {
                    selection.set(matches, selected: true)
                }
                Button(filtered ? "Clear matches" : "Clear all") {
                    selection.set(matches, selected: false)
                }
            }
            List(matches, id: \.self) { index in
                let file = selection.group.files[index]
                HStack {
                    Toggle(file.relativePath, isOn: Binding(
                        get: { !selection.omitted.contains(index) }, set: { selection.set(index, selected: $0) }
                    )).toggleStyle(.checkbox).lineLimit(1).truncationMode(.middle).help(file.relativePath)
                    Spacer()
                    Text(bytes(file.logicalBytes)).monospacedDigit().foregroundStyle(.secondary)
                }
            }.listStyle(.bordered).frame(height: 150)
            HStack {
                Text("\(selection.count) of \(selection.group.files.count) files selected · \(bytes(selection.bytes))")
                Spacer()
                if filtered { Text("Filter shows \(matches.count) files") }
            }.font(.callout).foregroundStyle(.secondary)
        }
    }

    private var settings: some View {
        VStack(alignment: .leading, spacing: 10) {
            Label("\(policy.extensionID.capitalized) · \(policy.codec.title) · \(policy.blockBytes / 1024) KiB · \(policy.deduplicate ? "Deduplication on" : "Deduplication off")",
                  systemImage: "externaldrive").font(.headline)
            HStack {
                Picker("Mounted volume", selection: $destination) {
                    Text("Choose a storage folder").tag("")
                    ForEach(locations, id: \.self) { path in
                        Text((path as NSString).abbreviatingWithTildeInPath).tag(path)
                    }
                    if !locations.contains(destination), !destination.isEmpty {
                        Text((destination as NSString).abbreviatingWithTildeInPath).tag(destination)
                    }
                }.lineLimit(1).truncationMode(.middle).help(destination)
                Button("Other…", action: choose)
            }
            TextField("New folder", text: $name).textFieldStyle(.roundedBorder)
            Text("Only a mounted volume with these settings can receive this copy. Files keep their relative paths. The originals stay in place, so the copy uses extra space.")
                .fixedSize(horizontal: false, vertical: true).font(.callout).foregroundStyle(.secondary)
            Text("Copy checks file contents. ACLs, resource forks, most extended attributes, sparse layouts and hard links are omitted. Use a standalone backup for databases.")
                .fixedSize(horizontal: false, vertical: true).font(.callout).foregroundStyle(.secondary)
            Toggle("I’ve stopped writes to these files and have a backup.", isOn: $confirmed).toggleStyle(.checkbox)
        }
    }

    private var actions: some View {
        HStack {
            if let task {
                ProgressView().controlSize(.small)
                Text(copied == selection.count ? "Verifying and flushing…" : "Copied \(copied) of \(selection.count) files")
                Spacer()
                Button("Stop") { task.cancel() }.keyboardShortcut(.cancelAction)
            } else {
                if !VolumeLocation.validName(name) { Text("Choose a valid new folder name.").foregroundStyle(.red) }
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Copy and verify", action: start)
                    .buttonStyle(.borderedProminent)
                    .disabled(!confirmed || destination.isEmpty || selection.count == 0 || !VolumeLocation.validName(name))
            }
        }
    }

    private func bytes(_ value: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: value, countStyle: .file)
    }

    private func choose() {
        let panel = NSOpenPanel()
        panel.message = "Choose the SmartDisk storage folder containing the mounted volume."
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url { destination = url.path }
    }

    private func start() {
        guard !busy, confirmed else { return }
        failure = nil
        copied = 0
        let files = selection.selected
        let progress: @MainActor @Sendable (Int) -> Void = { copied = $0 }
        let source = selection.group.source, target = URL(fileURLWithPath: destination, isDirectory: true)
        let name = name
        let worker = Task.detached(priority: .utility) {
            try await CopyClient().copy(from: source, files: files, to: target, name: name) { n in
                if n == 1 || n % 64 == 0 || n == files.count {
                    Task { @MainActor in progress(n) }
                }
            }
        }
        task = worker
        Task {
            defer { task = nil }
            do { folder = try await worker.value }
            catch { failure = error.localizedDescription }
        }
    }
}
