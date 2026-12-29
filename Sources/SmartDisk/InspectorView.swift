import AppKit
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

/// Keep a preview while the user creates a volume. Never persist file paths
/// or hashes. Any change to extension settings or rules invalidates it.
@Observable
@MainActor
final class PreviewSession {
    var folder: URL?
    var report: Report?
    private(set) var revision = UUID()

    func clear() {
        report = nil
        revision = UUID()
    }
}

@MainActor
struct InspectorView: View {
    @Binding var preference: String
    let session: PreviewSession
    let rules: StorageRules
    let locations: [String]
    let createVolume: (StoragePolicy) -> Void
    private var folder: URL? { session.folder }
    private var report: Report? { session.report }
    @State private var review: CopyGroup?
    @State private var comparison: CopyGroup?
    @State private var failure: String?
    @State private var scan: Task<Report, Error>?
    @State private var count = 0
    @State private var stopping = false
    private let choices = SmartDiskExtensions.all

    private var enabled: Set<String> {
        SmartDiskExtensions.enabled(in: preference)
    }

    private func selection(_ id: String) -> Binding<Bool> {
        Binding(get: { enabled.contains(id) }, set: { value in
            preference = SmartDiskExtensions.changing(preference, id: id, to: value)
            resetResults()
        })
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                Image(systemName: "doc.text.magnifyingglass")
                    .font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text("Storage preview").font(.title2.bold())
                    Text(rules.rules.isEmpty ? "Measure compression locally without changing your files." :
                        "Using \(rules.rules.count) custom rules. You can review matches before copying.")
                        .foregroundStyle(.secondary)
                }
                Spacer()
            }
            HStack {
                Image(systemName: "folder").foregroundStyle(.secondary)
                Text(folder?.path ?? "Choose a folder to inspect")
                    .lineLimit(1).truncationMode(.middle).help(folder?.path ?? "")
                Spacer()
                Button("Choose folder…", action: pickFolder).keyboardShortcut("o").disabled(scan != nil)
            }
            .padding(12).background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))

            VStack(spacing: 9) {
                HStack {
                    Text("Extensions").font(.headline)
                    Spacer()
                    column("Original").foregroundStyle(.secondary)
                    column("Estimated").foregroundStyle(.secondary)
                }
                VStack(spacing: 0) {
                    ForEach(choices, id: \.id) { choice in
                        if choice.id != choices.first?.id { Divider().padding(.leading, 12) }
                        row(choice)
                    }
                }
                .background(.background, in: RoundedRectangle(cornerRadius: 12))
                .overlay(RoundedRectangle(cornerRadius: 12).stroke(.separator, lineWidth: 0.5))
            }

            if let report {
                summary(report)
                if !report.manifest.isEmpty {
                    plan(report)
                }
            } else if let failure {
                Label(failure, systemImage: "exclamationmark.triangle").foregroundStyle(.red)
            } else {
                Text("Choose extensions for estimates and new volumes. Turning one off leaves existing data in place.")
                    .foregroundStyle(.secondary)
            }
            Divider()
            HStack {
                if let task = scan {
                    ProgressView().controlSize(.small)
                    Text(stopping ? "Stopping…" : "Inspected \(count) files").monospacedDigit()
                    Spacer()
                    Button("Cancel") { stopping = true; task.cancel() }
                        .keyboardShortcut(.cancelAction).disabled(stopping)
                } else {
                    Text("\(enabled.count) of \(choices.count) enabled").foregroundStyle(.secondary)
                    Spacer()
                    Button(report == nil ? "Estimate savings" : "Scan again", action: start)
                        .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                        .disabled(folder == nil || enabled.isEmpty)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .sheet(item: $review) { CopyPlanView(group: $0, locations: locations) }
        .sheet(item: $comparison) { CompareCodecsView(group: $0, createVolume: createVolume) }
        .onDisappear { scan?.cancel() }
    }

    private func row(_ choice: any StorageExtension) -> some View {
        let totals = report?.extensions[choice.id]
        return HStack(spacing: 10) {
            Toggle(choice.title, isOn: selection(choice.id))
                .labelsHidden().toggleStyle(.switch).controlSize(.small)
                .accessibilityLabel(choice.title).disabled(scan != nil)
            Image(systemName: choice.symbol).frame(width: 24).font(.title3)
                .foregroundStyle(enabled.contains(choice.id) ? Color.accentColor : Color.secondary)
            VStack(alignment: .leading, spacing: 3) {
                Text(choice.title).font(.headline)
                Text(choice.detail).font(.callout).foregroundStyle(.secondary)
                if let totals {
                    Text("\(totals.files) files" + (totals.repeated > 0 ? " · \(bytes(totals.repeated)) repeated" : ""))
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 0)
            column(totals.map { bytes($0.logical) } ?? "—")
            column(totals.map { bytes($0.payload) } ?? "—")
        }
        .padding(.vertical, 14).padding(.leading, 12)
    }

    private func column(_ value: String) -> some View {
        Text(value).monospacedDigit().frame(width: 104, alignment: .trailing).padding(.trailing, 12)
    }

    private func bytes(_ value: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: value, countStyle: .file)
    }

    private func summary(_ report: Report) -> some View {
        let total = report.extensions.values.reduce(Int64(0)) { $0 + $1.logical }
        let packed = report.extensions.values.reduce(Int64(0)) { $0 + $1.payload }
        return VStack(alignment: .leading, spacing: 6) {
            if total > 0 {
                Text("\(bytes(total - packed)) smaller · \(bytes(total)) → \(bytes(packed))").font(.headline)
                ProgressView(value: Double(packed), total: Double(total)).accessibilityLabel("Estimated size")
            } else if !report.manifest.isEmpty {
                Text("\(report.manifest.count) matching files are empty.").font(.headline)
            } else {
                Text("No matching data found. Try another folder or enable more extensions.").font(.headline)
            }
            Text("Estimates cover file content. A mounted volume uses different blocks and includes filesystem metadata.")
                .font(.callout).foregroundStyle(.secondary)
            if report.skipped > 0 || report.linked > 0 {
                Text("Skipped \(report.skipped) entries and \(report.linked) additional hard links.").font(.callout)
            }
            if report.indexFull { Text("Duplicate tracking reached its memory limit. Some repeats may be missed.") }
        }
    }

    private func plan(_ report: Report) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Matches by volume settings").font(.headline)
            ForEach(report.policies.keys.sorted(), id: \.self) { key in
                if let policy = report.policyDetails[key], let totals = report.policies[key] {
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 3) {
                            Text("\(policy.extensionID.capitalized) · \(policy.codec.title) · \(policy.blockBytes / 1024) KiB")
                            Text(policy.deduplicate ? "Deduplication on" : "Deduplication off")
                                .font(.callout).foregroundStyle(.secondary)
                            Text("\(totals.files) files · \(bytes(totals.logical)) → \(bytes(totals.payload))")
                                .font(.callout).foregroundStyle(.secondary)
                        }
                        Spacer()
                        if let folder {
                            Button("Compare codecs…") {
                                comparison = group(report, folder: folder, policy: policy)
                            }.disabled(totals.logical == 0)
                            if #available(macOS 26, *) {
                                Button("New volume…") { createVolume(policy) }
                                Button("Review files…") {
                                    review = group(report, folder: folder, policy: policy)
                                }
                            }
                        }
                    }
                    .padding(12).background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))
                }
            }
            if #available(macOS 26, *) {
                Text("Create or mount a matching volume, then review which files to copy. Existing files stay in place. New files written on a volume always use that volume’s settings.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func group(_ report: Report, folder: URL, policy: StoragePolicy) -> CopyGroup {
        CopyGroup(source: folder, policy: policy, files: report.manifest.filter { $0.policy == policy })
    }

    private func pickFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        if panel.runModal() == .OK {
            session.folder = panel.url
            resetResults()
        }
    }

    private func resetResults() { session.clear(); failure = nil; count = 0 }

    private func start() {
        guard let folder, scan == nil, !enabled.isEmpty else { return }
        resetResults()
        let selected = enabled, rules = rules, revision = session.revision
        let progress: @MainActor @Sendable (Int) -> Void = { count = $0 }
        let worker = Task.detached(priority: .utility) {
            try Inspector(rules: rules).inspect(folder, enabled: selected, collectManifest: true) { value in
                Task { @MainActor in progress(value) }
            }
        }
        scan = worker
        Task {
            defer { scan = nil; stopping = false }
            do {
                let result = try await worker.value
                if !worker.isCancelled && session.revision == revision { session.report = result }
            } catch is CancellationError {
                if session.revision == revision { resetResults() }
            } catch {
                failure = error.localizedDescription
            }
        }
    }
}
