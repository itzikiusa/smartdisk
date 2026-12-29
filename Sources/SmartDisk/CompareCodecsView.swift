import Foundation
import SmartDiskEngine
import SmartDiskKit
import SwiftUI

@MainActor
struct CompareCodecsView: View {
    private struct Request: Equatable, Sendable {
        let blockKiB: Int
        // Changing away from a size and back must still invalidate the first run.
        let revision = UUID()
    }

    private enum Phase {
        case comparing
        case ready(CodecComparison)
        case failed(String)
    }

    @Environment(\.dismiss) private var dismiss
    private let group: CopyGroup
    private let createVolume: (StoragePolicy) -> Void
    @State private var request: Request
    @State private var phase = Phase.comparing
    @State private var selected: Codec?
    @State private var pending: StoragePolicy?

    init(group: CopyGroup, createVolume: @escaping (StoragePolicy) -> Void) {
        self.group = group
        self.createVolume = createVolume
        _request = State(initialValue: Request(blockKiB: group.policy.blockBytes / 1024))
        _selected = State(initialValue: group.policy.codec)
    }

    private var busy: Bool {
        if case .comparing = phase { return true }
        return false
    }

    private var selection: StoragePolicy? {
        guard case let .ready(result) = phase, result.sampledBytes > 0,
              let selected, selected.isAvailable, result.rows.contains(where: { $0.codec == selected }),
              SmartDiskExtensions.all.contains(where: { $0.id == group.policy.extensionID && $0.volumeID != nil })
        else { return nil }
        return StoragePolicy(extensionID: group.policy.extensionID, codec: selected, blockBytes: request.blockKiB * 1024,
                             deduplicate: group.policy.deduplicateOverride)
    }

    var body: some View {
        let current = request
        return VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 14) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Compare codecs").font(.title2.bold())
                    Text("\(group.policy.extensionID.capitalized) · \(group.source.lastPathComponent)")
                        .foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle).help(group.source.path)
                }
                Spacer()
                Picker("Block size", selection: Binding(get: { request.blockKiB }, set: restart)) {
                    ForEach(VolumeCreation.blockSizesKiB, id: \.self) { size in
                        Text("\(size) KiB").tag(size)
                    }
                }
                .fixedSize()
                .help("Smaller blocks reduce work for small edits. Larger blocks may compress better.")
                Button("Run again", systemImage: "arrow.clockwise") { restart(request.blockKiB) }
                    .disabled(busy)
            }

            switch phase {
            case .comparing:
                ProgressView("Comparing a read-only sample of up to 16 MiB…")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            case let .failed(message):
                VStack(spacing: 12) {
                    Label("Couldn’t compare codecs", systemImage: "exclamationmark.triangle").font(.headline)
                    ScrollView {
                        Text(message).textSelection(.enabled).frame(maxWidth: .infinity)
                    }
                    .frame(maxHeight: 90)
                    Text("If the files have changed, close this sheet and scan again.").foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            case let .ready(result):
                if result.sampledBytes > 0, !result.rows.isEmpty {
                    measurements(result)
                } else {
                    Text("There’s no data to compare. Scan a folder with nonempty matching files.")
                        .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }

            Divider()
            HStack(spacing: 12) {
                if #available(macOS 26, *) {
                    Text("To copy with different settings, update the matching rule and scan again.")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                } else {
                    Text("Creating volumes requires macOS 26 or later.").foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
                Button(busy ? "Cancel" : "Close") { dismiss() }.keyboardShortcut(.cancelAction)
                if #available(macOS 26, *) {
                    Button("New volume…") {
                        guard let selection else { return }
                        pending = selection
                        dismiss()
                    }
                    .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction).disabled(selection == nil)
                    .help("Open New volume with the selected codec and block size")
                }
            }
        }
        .padding(22).frame(width: 776, height: 508)
        .task(id: current) { await compare(current) }
        .onDisappear {
            if let policy = pending {
                pending = nil
                createVolume(policy)
            }
        }
    }

    @ViewBuilder
    private func measurements(_ result: CodecComparison) -> some View {
        let files = group.files.count == 1 ? "1 file" : "\(result.sampledFiles) of \(group.files.count) files"
        let blocks = result.sampledBlocks == 1 ? "1 block" : "\(result.sampledBlocks) blocks"
        Text("Sampled \(size(result.sampledBytes)) of \(size(result.totalBytes)) · \(files) · \(blocks)")
            .monospacedDigit()
        // Only nonzero blocks enter the timed codec loops. The raw row has
        // exactly their original length, even when the sample is mostly holes.
        let timedBytes = result.rows.first { $0.codec == .raw }?.payloadBytes ?? 0
        let rows = result.rows.map { CodecMeasurement(row: $0, original: result.sampledBytes, timedBytes: timedBytes) }
        Table(rows, selection: $selected) {
            TableColumn("Codec") { row in Text(row.id.title).help(row.id.detail) }
                .width(min: 116, ideal: 132)
            TableColumn("Data size") { row in number(size(row.payload)) }
                .width(min: 84, ideal: 94)
            TableColumn("Saved") { row in number(row.saved) }
                .width(min: 58, ideal: 64)
            TableColumn("Ratio") { row in number(row.ratio) }
                .width(min: 65, ideal: 70)
            TableColumn("Encode MiB/s") { row in number(row.encode) }
                .width(min: 100, ideal: 108)
            TableColumn("Decode MiB/s") { row in number(row.decode).padding(.trailing, 10) }
                .width(min: 104, ideal: 110)
        }
        .tableStyle(.inset).alternatingRowBackgrounds(.enabled)
        .accessibilityLabel("Codec measurements")

        VStack(alignment: .leading, spacing: 7) {
            if let selected {
                HStack(alignment: .firstTextBaseline) {
                    Text(selected.title).font(.headline)
                    Text(selected.detail)
                }
            } else {
                Text("Select a codec to see its tradeoffs.")
            }
            if rows.allSatisfy({ $0.payload == 0 }) {
                Text("All sampled blocks contained only zeros. Ratio and speed are unavailable.")
                    .font(.callout).foregroundStyle(.secondary)
            }
            Text("Ratio divides sample size by stored size. Each block is tested separately. All-zero blocks count toward savings and are skipped for timing. Results exclude block sharing, filesystem costs and disk I/O. Codec speeds can’t predict build time.")
                .font(.callout).foregroundStyle(.secondary)
        }
        .fixedSize(horizontal: false, vertical: true)
    }

    private func number(_ value: String) -> some View {
        Text(value).monospacedDigit().lineLimit(1).help(value == "—" ? "No applicable measurement" : value)
            .frame(maxWidth: .infinity, alignment: .trailing)
    }

    private func size(_ bytes: Int64) -> String {
        let units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
        var amount = Double(bytes), index = 0
        while amount >= 1024 && index < units.count - 1 {
            amount /= 1024
            index += 1
        }
        return amount.formatted(.number.precision(.fractionLength(0...2))) + " " + units[index]
    }

    private func restart(_ blockKiB: Int) {
        phase = .comparing
        request = Request(blockKiB: blockKiB)
    }

    private func compare(_ current: Request) async {
        guard current == request, !Task.isCancelled else { return }
        let source = group.source, files = group.files
        let worker = Task.detached(priority: .utility) {
            try Task.checkCancellation()
            return try CodecComparison.compare(source: source, files: files, blockBytes: current.blockKiB * 1024)
        }
        do {
            let result = try await withTaskCancellationHandler {
                try await worker.value
            } onCancel: {
                worker.cancel()
            }
            guard current == request, !Task.isCancelled else { return }
            if !result.rows.contains(where: { $0.codec == selected }) { selected = result.rows.first?.codec }
            phase = .ready(result)
        } catch {
            guard current == request, !Task.isCancelled else { return }
            phase = .failed(error.localizedDescription)
        }
    }
}

private struct CodecMeasurement: Identifiable {
    let id: Codec
    let payload: Int64
    let saved: String
    let ratio: String
    let encode: String
    let decode: String

    init(row: CodecComparison.Row, original: Int64, timedBytes: Int64) {
        id = row.codec
        payload = row.payloadBytes
        let fraction = Double(row.payloadBytes) / Double(original)
        saved = (1 - fraction).formatted(.percent.precision(.fractionLength(1)))
        ratio = fraction > 0 ? (1 / fraction).formatted(.number.precision(.fractionLength(2))) + "×" : "—"
        func speed(_ seconds: Double) -> String {
            guard row.codec != .raw, timedBytes > 0, seconds > 0, seconds.isFinite else { return "—" }
            let rate = Double(timedBytes) / 1_048_576 / seconds
            return rate.isFinite ? rate.formatted(.number.precision(.fractionLength(1))) : "—"
        }
        encode = speed(row.encodeSeconds)
        // When all blocks fell back to raw there was no decompression to time.
        decode = row.payloadBytes < timedBytes ? speed(row.decodeSeconds) : "—"
    }
}
