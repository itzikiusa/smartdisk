import AppKit
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

/// Edits, including the choice to enable an extension, remain local until
/// the entire ruleset passes the same validation as a stored configuration.
struct StorageRuleDraft: Identifiable, Equatable {
    enum Example: String, CaseIterable {
        case rust = "Rust caches…", go = "Go caches…", sources = "Source code…"
        case sqlite = "SQLite…", media = "Photos and video…"
    }

    let id: UUID
    let editing: Bool
    var folder: String?
    var patterns: String
    var usesVolume: Bool
    var extensionID: String
    var codec = Codec.lz4
    var blockBytes = 64 * 1024
    var deduplicate: Bool?
    var enableOnSave = false

    init(preference: String, folder: String? = nil, rule: StorageRule? = nil, example: Example? = nil) {
        // Override in folder copies the rule and keeps its original intact.
        let existingID = folder == nil ? rule?.id : nil
        id = existingID ?? UUID()
        editing = existingID != nil
        self.folder = folder ?? rule?.folder
        patterns = rule?.patterns.joined(separator: ", ") ?? ""
        usesVolume = rule == nil || rule?.policy != nil
        extensionID = SmartDiskExtensions.suggestedID(in: preference)
        if let policy = rule?.policy {
            extensionID = policy.extensionID
            codec = policy.codec
            blockBytes = policy.blockBytes
            deduplicate = policy.deduplicateOverride
        } else {
            selectExtension(extensionID)
        }
        switch example {
        case .rust:
            selectExtension("rust")
            patterns = "rlib, rmeta"
        case .go:
            selectExtension("go")
            patterns = "a"
        case .sources:
            selectExtension("development")
            patterns = "rs, go, swift, ts"
        case .sqlite:
            selectExtension("databases")
            patterns = "db, sqlite, sqlite3"
        case .media:
            usesVolume = false
            patterns = "jpg, jpeg, heic, png, mov, mp4"
        case nil: break
        }
    }

    mutating func selectExtension(_ id: String) {
        guard let profile = SmartDiskExtensions.all.first(where: { $0.id == id }) else { return }
        extensionID = id
        codec = profile.codec
        blockBytes = profile.blockBytes
        deduplicate = nil
        enableOnSave = false
    }

    private var suffixes: [String] {
        patterns.components(separatedBy: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
    }

    var warnAboutGlobalArchiveRule: Bool {
        usesVolume && extensionID == "go" && folder == nil &&
            suffixes.contains { ["a", ".a", "*.a"].contains($0.lowercased()) }
    }

    func applying(to current: StorageRules) throws -> StorageRules {
        let policy = usesVolume ? StoragePolicy(extensionID: extensionID, codec: codec, blockBytes: blockBytes,
                                                deduplicate: deduplicate) : nil
        let updated = StorageRule(id: id, folder: folder, patterns: suffixes, policy: policy)
        var entries = current.rules
        if editing {
            guard let index = entries.firstIndex(where: { $0.id == id }) else {
                throw VolumeError(message: "This rule has been removed. Cancel and add a new rule.")
            }
            entries[index] = updated
        } else {
            entries.append(updated)
        }
        let result = try StorageRules(rules: entries).validated()
        _ = try result.document()
        return result
    }

    func updatedPreference(_ current: String) -> String {
        guard usesVolume && enableOnSave else { return current }
        return SmartDiskExtensions.changing(current, id: extensionID, to: true)
    }
}

@MainActor
struct RuleEditorView: View {
    @Environment(\.dismiss) private var dismiss
    @State private var draft: StorageRuleDraft
    @Binding var rules: StorageRules
    @Binding var preference: String
    @State private var failure: String?
    @FocusState private var enteringPatterns: Bool

    init(draft: StorageRuleDraft, rules: Binding<StorageRules>, preference: Binding<String>) {
        _draft = State(initialValue: draft)
        _rules = rules
        _preference = preference
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(draft.editing ? "Edit rule" : "Add rule").font(.title2.bold())
            Grid(alignment: .leading, horizontalSpacing: 16, verticalSpacing: 12) {
                GridRow {
                    Text("Apply in").gridColumnAlignment(.trailing)
                    HStack {
                        if let folder = draft.folder {
                            Label((folder as NSString).abbreviatingWithTildeInPath, systemImage: "folder")
                                .lineLimit(1).truncationMode(.middle).help(folder)
                            Spacer(minLength: 0)
                            Button("All folders") { draft.folder = nil }
                        } else {
                            Text("All folders")
                            Spacer(minLength: 0)
                        }
                        Button(draft.folder == nil ? "Choose folder…" : "Change…") {
                            if let path = Self.chooseFolder(current: draft.folder) { draft.folder = path }
                        }
                    }
                }
                GridRow(alignment: .firstTextBaseline) {
                    Text("File types")
                    VStack(alignment: .leading, spacing: 5) {
                        TextField("rs, .rlib, *.tar.gz", text: $draft.patterns)
                            .textFieldStyle(.roundedBorder).accessibilityLabel("File patterns")
                            .focused($enteringPatterns)
                        Text("Separate suffixes with commas. Use * to match every file.")
                            .font(.callout).foregroundStyle(.secondary)
                        if draft.warnAboutGlobalArchiveRule {
                            Text("Other tools also use .a archives. Choose a project folder to limit this rule.")
                                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
                GridRow {
                    Text("Action")
                    Picker("Action", selection: $draft.usesVolume) {
                        Text("Use a volume").tag(true)
                        Text("Leave on native disk").tag(false)
                    }
                    .pickerStyle(.segmented).labelsHidden()
                }
                if draft.usesVolume {
                    policyRows
                } else {
                    GridRow {
                        Color.clear.gridCellUnsizedAxes([.horizontal, .vertical])
                        Text("Skip matching files even if an enabled extension would pick them up. This works well for photos and videos that are already compressed.")
                            .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            if let failure {
                Label(failure, systemImage: "exclamationmark.triangle")
                    .foregroundStyle(.red).lineLimit(3).help(failure)
            }
            Divider()
            HStack {
                Text("Saving a rule leaves your files in place.").font(.callout).foregroundStyle(.secondary)
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button(draft.editing ? "Save changes" : "Add rule", action: save)
                    .keyboardShortcut(.defaultAction)
                    .disabled(draft.patterns.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(24).frame(width: 586)
        .onAppear { enteringPatterns = true }
        .onChange(of: draft) { _, _ in failure = nil }
    }

    @ViewBuilder
    private var policyRows: some View {
        GridRow(alignment: .firstTextBaseline) {
            Text("Extension")
            VStack(alignment: .leading, spacing: 6) {
                Picker("Extension", selection: Binding(get: { draft.extensionID }, set: { draft.selectExtension($0) })) {
                    ForEach(SmartDiskExtensions.all, id: \.id) { profile in
                        Label(profile.title, systemImage: profile.symbol).tag(profile.id)
                    }
                }
                .labelsHidden()
                if !SmartDiskExtensions.enabled(in: preference).contains(draft.extensionID) {
                    Toggle("Enable this extension across SmartDisk on save", isOn: $draft.enableOnSave)
                    if !draft.enableOnSave {
                        Text("Disabled. Matching files stay on the native disk until enabled.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                } else {
                    Text("The volume must match all three settings below.")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        GridRow(alignment: .firstTextBaseline) {
            Text("Codec")
            VStack(alignment: .leading, spacing: 5) {
                Picker("Codec", selection: $draft.codec) {
                    ForEach(Codec.available, id: \.rawValue) { codec in
                        Text(codec.title).tag(codec)
                    }
                    if !draft.codec.isAvailable {
                        Text("\(draft.codec.title) (unavailable)").tag(draft.codec).disabled(true)
                    }
                }
                .labelsHidden()
                Text(draft.codec.detail).font(.callout).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        GridRow(alignment: .firstTextBaseline) {
            Text("Block size")
            VStack(alignment: .leading, spacing: 5) {
                Picker("Block size", selection: $draft.blockBytes) {
                    ForEach(VolumeCreation.blockSizesKiB, id: \.self) { size in
                        Text("\(size) KiB").tag(size * 1024)
                    }
                }
                .labelsHidden().pickerStyle(.segmented)
                Text("Smaller blocks reduce work for small edits. Larger blocks can compress better.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
        GridRow(alignment: .firstTextBaseline) {
            Text("Deduplication")
            DeduplicationPicker(selection: $draft.deduplicate,
                                defaultValue: SmartDiskExtensions.all.first { $0.id == draft.extensionID }?.sharesBlocks)
        }
    }

    private func save() {
        do {
            let updated = try draft.applying(to: rules)
            rules = updated
            let enabled = draft.updatedPreference(preference)
            if preference != enabled { preference = enabled }
            dismiss()
        } catch {
            failure = error.localizedDescription
        }
    }

    static func chooseFolder(current: String? = nil) -> String? {
        let panel = NSOpenPanel()
        panel.title = "Choose a folder for this rule"
        panel.message = "This rule also applies to subfolders."
        panel.prompt = "Choose"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = false
        panel.allowsMultipleSelection = false
        if let current { panel.directoryURL = URL(fileURLWithPath: current, isDirectory: true) }
        guard panel.runModal() == .OK, let url = panel.url else { return nil }
        return url.resolvingSymlinksInPath().standardizedFileURL.path
    }
}
