import AppKit
import SmartDiskEngine
import SwiftUI
import UniformTypeIdentifiers

/// Keep each app's choices local. If saved settings are unreadable, don't
/// silently replace a rule that could exclude files from the next scan.
@Observable
@MainActor
final class RuleLibrary {
    static let key = BuildPlacement.Preference.rules
    private let defaults: UserDefaults
    private(set) var current: StorageRules?
    private(set) var failure: String?

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        if defaults.object(forKey: Self.key) == nil {
            current = StorageRules()
        } else if let data = defaults.data(forKey: Self.key) {
            do { current = try StorageRules(document: data) }
            catch { failure = error.localizedDescription }
        } else {
            failure = "The saved rules have an unknown format."
        }
    }

    func replace(with rules: StorageRules) throws {
        let validated = try rules.validated()
        let data = try validated.document()
        defaults.set(data, forKey: Self.key)
        current = validated
        failure = nil
    }

    func export(to url: URL) throws {
        // Also allow rescuing a document from an app running on an older Mac.
        let data = try current?.document() ?? defaults.data(forKey: Self.key)
        guard let data else { throw VolumeError(message: "The stored rules could not be read.") }
        try data.write(to: url, options: .withoutOverwriting)
    }
}

@MainActor
struct RuleSettingsView: View {
    let book: RuleLibrary
    @Binding var preference: String
    let createVolume: (StoragePolicy) -> Void
    @State private var proposed: StorageRules?
    @State private var failure: String?

    var body: some View {
        if let failure {
            Label(failure, systemImage: "exclamationmark.triangle").foregroundStyle(.red)
        }
        if let current = book.current {
            StorageRulesView(preference: $preference, rules: Binding(
                get: { book.current ?? current }, set: save
            ), createVolume: createVolume)
        } else {
            Label("Unable to load storage rules", systemImage: "exclamationmark.triangle").font(.headline)
            Text(book.failure ?? "These settings are unavailable.").textSelection(.enabled)
            Text("Export a copy before replacing the saved rules. Storage preview is paused.")
            Button("Reset rules…") { proposed = StorageRules() }
        }
        Divider()
        HStack {
            Text("Rule files include chosen folder paths. Each app keeps its own settings.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Spacer()
            Button("Import…", action: load)
            Button("Export…", action: export)
        }
        .alert("Replace the saved rules?", isPresented: Binding(
            get: { proposed != nil }, set: { if !$0 { proposed = nil } }
        ), presenting: proposed) { incoming in
            Button("Replace rules", role: .destructive) { save(incoming) }
            Button("Cancel", role: .cancel) {}
        } message: { incoming in
            Text("The new list contains \(incoming.rules.count) rules. Enabled extensions, volumes and existing files stay unchanged.")
        }
    }

    private func save(_ rules: StorageRules) {
        do {
            try book.replace(with: rules)
            failure = nil
        } catch { failure = error.localizedDescription }
    }

    private func load() {
        let panel = NSOpenPanel()
        panel.title = "Import SmartDisk rules"
        panel.allowedContentTypes = [.json]
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do {
            proposed = try StorageRules.readDocument(at: url)
            failure = nil
        } catch { failure = error.localizedDescription }
    }

    private func export() {
        let panel = NSSavePanel()
        panel.title = "Export SmartDisk rules"
        panel.message = "Choose a new file. Folder overrides include absolute paths."
        panel.nameFieldStringValue = "SmartDisk Rules.json"
        panel.allowedContentTypes = [.json]
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do {
            try book.export(to: url)
            failure = nil
        } catch { failure = error.localizedDescription }
    }
}
