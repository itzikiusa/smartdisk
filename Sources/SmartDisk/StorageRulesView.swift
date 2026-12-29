import AppKit
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

@MainActor
struct StorageRulesView: View {
    @Binding var preference: String
    @Binding var rules: StorageRules
    let createVolume: (StoragePolicy) -> Void
    @State private var editor: StorageRuleDraft?
    @State private var deletion: StorageRule?
    @State private var failure: String?

    init(preference: Binding<String>, rules: Binding<StorageRules>, createVolume: @escaping (StoragePolicy) -> Void) {
        _preference = preference
        _rules = rules
        self.createVolume = createVolume
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack(spacing: 12) {
                Image(systemName: "slider.horizontal.3")
                    .font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text("Storage rules").font(.title2.bold())
                    Text("Review matches in Storage preview before copying. Rules leave existing files and volumes unchanged.")
                        .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
            if let failure {
                Label(failure, systemImage: "exclamationmark.triangle").foregroundStyle(.red)
            }
            section(folder: false)
            section(folder: true)
            Label {
                Text("The deepest matching folder wins, followed by general rules. Within each scope, the longest suffix wins and * comes last. Unmatched files use the enabled extensions.")
                    .fixedSize(horizontal: false, vertical: true)
            } icon: {
                Image(systemName: "info.circle")
            }
            .font(.callout).foregroundStyle(.secondary)
        }
        .sheet(item: $editor) { initial in
            RuleEditorView(draft: initial, rules: $rules, preference: $preference)
        }
        .alert("Delete this rule?", isPresented: Binding(
            get: { deletion != nil }, set: { if !$0 { deletion = nil } }
        ), presenting: deletion) { rule in
            Button("Delete rule", role: .destructive) { remove(rule) }
            Button("Cancel", role: .cancel) {}
        } message: { rule in
            Text("Other rules can match \(rule.patterns.joined(separator: ", ")) on the next preview. Existing files stay in place.")
        }
    }

    private func section(folder: Bool) -> some View {
        let items = rules.rules.filter { ($0.folder != nil) == folder }
        return VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text(folder ? "Folder overrides" : "General rules").font(.headline)
                Spacer()
                if !folder && !items.isEmpty {
                    Menu("Examples") { examples }
                        .fixedSize()
                }
                if folder {
                    Button("Choose folder…", systemImage: "folder.badge.plus") {
                        if let path = RuleEditorView.chooseFolder() {
                            present(StorageRuleDraft(preference: preference, folder: path))
                        }
                    }
                    .help("Add a rule for a folder and its subfolders")
                } else {
                    Button("Add rule…", systemImage: "plus") { present(StorageRuleDraft(preference: preference)) }
                        .buttonStyle(.borderedProminent)
                }
            }
            VStack(alignment: .leading, spacing: 0) {
                if items.isEmpty {
                    if folder {
                        Text("Choose a folder to override general rules. Enter * to match every file there and in its subfolders.")
                            .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true).padding(16)
                    } else {
                        VStack(alignment: .leading, spacing: 10) {
                            Text("Start from an example and adjust the settings before saving.").foregroundStyle(.secondary)
                            HStack { examples }
                        }
                        .padding(16)
                    }
                }
                ForEach(items) { rule in
                    if rule.id != items.first?.id { Divider().padding(.leading, 14) }
                    row(rule)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(.background, in: RoundedRectangle(cornerRadius: 12))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(.separator, lineWidth: 0.5))
        }
    }

    private var examples: some View {
        ForEach(StorageRuleDraft.Example.allCases, id: \.self) { example in
            Button(example.rawValue) { present(StorageRuleDraft(preference: preference, example: example)) }
        }
    }

    private func row(_ rule: StorageRule) -> some View {
        let names = rule.patterns.map { $0 == "*" ? "*" : "*." + $0 }.joined(separator: ", ")
        let profile = SmartDiskExtensions.all.first { $0.id == rule.policy?.extensionID }
        let enabled = SmartDiskExtensions.enabled(in: preference)
        return HStack(spacing: 12) {
            Image(systemName: profile?.symbol ?? "internaldrive")
                .foregroundStyle(.secondary).font(.title3).frame(width: 22)
            VStack(alignment: .leading, spacing: 3) {
                if let folder = rule.folder {
                    Label((folder as NSString).abbreviatingWithTildeInPath, systemImage: "folder")
                        .lineLimit(1).truncationMode(.middle).help(folder)
                }
                Text(names).font(.system(.body, design: .monospaced).weight(.semibold))
                    .lineLimit(2).help(names)
                if let policy = rule.policy {
                    let mode = policy.deduplicate ? "on" : "off"
                    let sharing = policy.deduplicateOverride == nil ? "automatic (\(mode))" : mode
                    Text("\(profile?.title ?? policy.extensionID) · \(policy.codec.title) · \(policy.blockBytes / 1024) KiB · Deduplication \(sharing)")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    if !policy.codec.isAvailable {
                        Text("Codec unavailable on this Mac").font(.callout).foregroundStyle(.orange)
                    } else if !enabled.contains(policy.extensionID) {
                        Text("Extension disabled · Matching files stay on the native disk")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                } else {
                    Text("Leave on native disk").font(.callout).foregroundStyle(.secondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            if let policy = rule.policy, profile != nil, policy.codec.isAvailable {
                if !enabled.contains(policy.extensionID) {
                    Button("Enable extension") {
                        preference = SmartDiskExtensions.changing(preference, id: policy.extensionID, to: true)
                    }
                    .help("Enable this extension across all rules, previews and new volumes")
                } else if #available(macOS 26, *) {
                    Button("Create volume…") { createVolume(policy) }
                        .help("Open New volume with this extension, codec, block size and deduplication setting")
                }
            }
            Button("Edit…") { present(StorageRuleDraft(preference: preference, rule: rule)) }
                .accessibilityLabel("Edit rule for \(names)")
            Button(role: .destructive) { deletion = rule } label: { Label("Delete rule", systemImage: "trash") }
                .labelStyle(.iconOnly).buttonStyle(.plain).foregroundStyle(.secondary)
                .help("Delete this rule").accessibilityLabel("Delete rule for \(names)")
        }
        .padding(14)
        .contextMenu {
            Button("Override in folder…", systemImage: "folder.badge.plus") {
                if let folder = RuleEditorView.chooseFolder(current: rule.folder) {
                    present(StorageRuleDraft(preference: preference, folder: folder, rule: rule))
                }
            }
        }
    }

    private func present(_ draft: StorageRuleDraft) {
        failure = nil
        editor = draft
    }

    private func remove(_ rule: StorageRule) {
        do {
            rules = try StorageRules(rules: rules.rules.filter { $0.id != rule.id }).validated()
            failure = nil
        } catch {
            failure = error.localizedDescription
        }
    }
}
