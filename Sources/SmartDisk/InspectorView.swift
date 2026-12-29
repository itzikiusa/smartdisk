import AppKit
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

@MainActor
struct InspectorView: View {
    @AppStorage("enabledExtensions") private var preference = ""
    @State private var folder: URL?
    @State private var report: Report?
    @State private var failure: String?
    @State private var scan: Task<Report, Error>?
    @State private var count = 0
    @State private var stopping = false
    private let choices = Array(Registry.standard.extensions.reversed())

    private var enabled: Set<String> {
        Set(preference.split(separator: ",").map(String.init)).intersection(choices.map(\.id))
    }

    private func selection(_ id: String) -> Binding<Bool> {
        Binding(get: { enabled.contains(id) }, set: { value in
            var updated = enabled
            if value { updated.insert(id) } else { updated.remove(id) }
            preference = updated.sorted().joined(separator: ",")
            resetResults()
        })
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                Image(systemName: "externaldrive.badge.magnifyingglass")
                    .font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text("Storage preview").font(.title2.bold())
                    Text("Measure compression locally without changing your files.").foregroundStyle(.secondary)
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
            } else if let failure {
                Label(failure, systemImage: "exclamationmark.triangle").foregroundStyle(.red)
            } else {
                Text("Choose the categories you want to include. SmartDisk remembers these choices on this Mac.")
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
        .padding(24).frame(width: 730)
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
            } else {
                Text("No matching data found. Try another folder or enable more extensions.").font(.headline)
            }
            Text("Estimated file content only. Disk allocation, APFS clones and storage metadata can change actual savings.")
                .font(.callout).foregroundStyle(.secondary)
            if report.skipped > 0 || report.linked > 0 {
                Text("Skipped \(report.skipped) entries and \(report.linked) additional hard links.").font(.callout)
            }
            if report.indexFull { Text("Duplicate tracking reached its memory limit. Some repeats may be missed.") }
        }
    }

    private func pickFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        if panel.runModal() == .OK {
            folder = panel.url
            resetResults()
        }
    }

    private func resetResults() { report = nil; failure = nil; count = 0 }

    private func start() {
        guard let folder, scan == nil, !enabled.isEmpty else { return }
        resetResults()
        let selected = enabled
        let progress: @MainActor @Sendable (Int) -> Void = { count = $0 }
        let worker = Task.detached(priority: .utility) {
            try Inspector().inspect(folder, enabled: selected) { value in
                Task { @MainActor in progress(value) }
            }
        }
        scan = worker
        Task {
            defer { scan = nil; stopping = false }
            do {
                let result = try await worker.value
                if !worker.isCancelled { report = result }
            } catch is CancellationError {
                resetResults()
            } catch {
                failure = error.localizedDescription
            }
        }
    }
}
