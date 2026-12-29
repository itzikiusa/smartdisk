import AppKit
import SmartDiskKit
import SwiftUI

@MainActor
struct VolumeDetails: View {
    let library: VolumeLibrary
    let path: String
    @Binding var preference: String
    @State private var cachePlan: LanguageCachePlan?
    @State private var useRules = false
    @State private var choosingExport = false

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                Image(systemName: "externaldrive")
                    .font(.system(size: 30)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text(URL(fileURLWithPath: path).lastPathComponent)
                        .font(.title2.bold()).lineLimit(1).truncationMode(.middle).help(path)
                    if let state = library.status {
                        let title = SmartDiskExtensions.all.first { $0.id == state.id }?.title ?? state.id
                        let condition = state.cleanupPending == true ? "Eject pending" : (state.mounted ? "Mounted" : "Ejected")
                        Text("\(title) · \(condition)")
                            .foregroundStyle(.secondary)
                    } else {
                        Text(library.busy ? "Checking volume…" : "Status unavailable").foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Button("Refresh", systemImage: "arrow.clockwise") { library.refresh(path) }
                    .keyboardShortcut("r").help("Refresh volume status and disk usage")
                if let state = library.status {
                    if state.cleanupPending == true {
                        Button("Retry Eject", systemImage: "eject", action: library.toggleMount)
                            .buttonStyle(.borderedProminent)
                    } else if state.mounted {
                        Button("Eject", systemImage: "eject", action: library.toggleMount)
                    } else {
                        Button("Verify", systemImage: "checkmark.shield", action: library.verify)
                            .help("Check stored blocks while the volume is ejected")
                        if SmartDiskExtensions.enabled(in: preference).contains(state.id) {
                            Button("Mount", action: library.toggleMount)
                                .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                                .disabled(!library.canMount)
                        }
                    }
                }
            }

            if let state = library.status {
                if let error = state.storageError {
                    VStack(alignment: .leading, spacing: 6) {
                        Label("Storage error", systemImage: "exclamationmark.triangle.fill")
                            .font(.headline).foregroundStyle(.red)
                        if !error.isEmpty { Text(error).textSelection(.enabled) }
                        if state.cleanupPending == true {
                            Text("Stop all jobs using this volume and choose Retry Eject. Verify the volume after ejecting.")
                        } else if state.mounted {
                            Text("Stop all jobs using this volume. Eject it and verify its storage before using it again.")
                        } else {
                            Text("Keep this volume ejected and verify its storage before using it again.")
                        }
                    }
                    .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                    .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
                }
                DiskUsage(state: state, verification: library.verification)
                if state.cleanupPending == true && state.storageError == nil {
                    Label("SmartDisk is still connected to the storage folder. Close any files in use and retry ejecting before moving it.",
                          systemImage: "exclamationmark.triangle")
                } else if state.accessible {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("Mounted folder").font(.headline)
                        HStack {
                            Text(state.mountpoint).textSelection(.enabled)
                                .lineLimit(1).truncationMode(.middle).help(state.mountpoint)
                                .frame(maxWidth: .infinity, alignment: .leading)
                            CopyButton(label: "Copy path", value: state.mountpoint)
                            Button("Show in Finder") {
                                NSWorkspace.shared.open(URL(fileURLWithPath: state.mountpoint))
                            }
                            .buttonStyle(.borderedProminent)
                        }
                    }
                    volumeGuidance(state)
                } else if state.canExport {
                    offlineGuidance(state)
                }
            } else if !library.busy {
                Text("Check that the storage folder is available, then refresh or open its new location.")
                    .foregroundStyle(.secondary)
            }

            Divider()
            HStack {
                Text("Storage folder").font(.callout).foregroundStyle(.secondary)
                Text(path).font(.callout).textSelection(.enabled)
                    .lineLimit(1).truncationMode(.middle).help(path)
                Spacer(minLength: 0)
                if library.status?.needsEject != true {
                    Button("Forget location") { library.forgetLocation(path) }
                        .help("Remove this shortcut from the sidebar. The stored data stays on disk.")
                }
            }
            Text("Experimental volume. Keep separate backups and eject before moving its storage folder.")
                .font(.callout).foregroundStyle(.secondary)
        }
        .sheet(isPresented: $choosingExport) {
            if let state = library.status {
                ExportImageView(volume: state, onExport: library.export)
            }
        }
    }

    @ViewBuilder
    private func offlineGuidance(_ state: VolumeStatus) -> some View {
        if library.verification == .failed {
            Label("Verification failed. Keep the volume ejected. If the check keeps failing, restore a separate backup or rebuild disposable data in a new volume.",
                  systemImage: "exclamationmark.triangle")
        } else if state.verificationRequired == true {
            Label(state.recoveryNotice ?? "The last session may have been interrupted. Preserve the whole folder before choosing Verify.",
                  systemImage: "exclamationmark.triangle")
        } else {
            if library.verification == .passed {
                Label("Stored blocks verified.", systemImage: "checkmark.circle")
            }
            if let notice = state.recoveryNotice {
                Label(notice, systemImage: "exclamationmark.triangle")
            }
            if SmartDiskExtensions.all.contains(where: { $0.id == state.id }) {
                if !SmartDiskExtensions.enabled(in: preference).contains(state.id) {
                    Button("Enable extension") {
                        preference = SmartDiskExtensions.changing(preference, id: state.id, to: true)
                    }
                    Text("Enable this extension to mount the saved volume.").foregroundStyle(.secondary)
                } else {
                    Text("Mount this volume to use your files again.").foregroundStyle(.secondary)
                }
            } else {
                Text("This version of SmartDisk does not support the saved extension.")
                    .foregroundStyle(.secondary)
            }
        }
        HStack {
            if let image = library.exportedImage {
                Label("Exported \(image.lastPathComponent)", systemImage: "checkmark.circle")
                    .lineLimit(1).truncationMode(.middle).help(image.path)
                Button("Reveal in Finder") {
                    NSWorkspace.shared.activateFileViewerSelecting([image])
                }
            }
            Spacer(minLength: 0)
            Button("Export recovery image…", systemImage: "square.and.arrow.up") {
                choosingExport = true
            }
            .help("Verify this volume and export a new .raw image")
            .keyboardShortcut("e", modifiers: [.command, .shift])
        }
    }

    @ViewBuilder
    private func volumeGuidance(_ state: VolumeStatus) -> some View {
        switch state.id {
        case "builds", "go", "rust":
            LanguageCacheControls(volume: state, choice: $cachePlan, useRules: $useRules)
        case "databases":
            Text("Use a test database or a consistent snapshot. Close all database connections before ejecting.")
                .foregroundStyle(.secondary)
        default:
            Text("Put a copy of a project in the mounted folder. Close its editors and build tools before ejecting.")
                .foregroundStyle(.secondary)
        }
    }
}

extension VolumeStatus {
    /// Never reuse a previous measurement after a failed verification or remount.
    func verifiedSharing(after check: VolumeLibrary.Verification?) -> BlockSharing? {
        guard check == .passed, canMount, sharedBlocks == true else { return nil }
        return sharing
    }
}

private struct DiskUsage: View {
    let state: VolumeStatus
    let verification: VolumeLibrary.Verification?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Volume usage").font(.headline)
                Spacer()
                Text("\(format(state.capacityBytes)) capacity").foregroundStyle(.secondary)
            }
            if state.accessible, let used = state.usedBytes {
                amount("Used in APFS", used, tint: .secondary)
            }
            amount("On disk", state.physicalBytes, tint: .accentColor)
            if let engine = state.engineLabel(bundleID: Bundle.main.bundleIdentifier) {
                Text(engine).font(.callout).foregroundStyle(.secondary)
            }
            HStack {
                Text([state.codecTitle, state.blockBytes.map { "\(format($0)) blocks" },
                      state.sharedBlocks.map { $0 ? "Deduplication on" : "Deduplication off" }].compactMap { $0 }.joined(separator: " · "))
                Spacer()
                if let available = state.hostAvailableBytes {
                    Text("\(format(available)) free on storage disk")
                }
            }
            .font(.callout).foregroundStyle(.secondary)
            if let count = state.originalBlockWrites {
                Label(count == 1
                      ? "SmartDisk kept one block uncompressed after checking the encoded bytes."
                      : "SmartDisk kept the original bytes for \(count.formatted()) writes this session after checking compression.",
                      systemImage: "info.circle")
                    .font(.callout).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if state.accessible, let used = state.usedBytes, state.physicalBytes > 0, used > 0 {
                let factor = Double(used) / Double(state.physicalBytes)
                Text("At last check, APFS used \(factor, format: .number.precision(.fractionLength(2)))× the space on disk. Both estimates include metadata.")
                    .font(.callout).foregroundStyle(.secondary)
            } else if let sharing = state.verifiedSharing(after: verification) {
                let saved = format(Int64(clamping: sharing.savedBytes))
                VStack(alignment: .leading, spacing: 4) {
                    Text("\(sharing.sharedSlots.formatted()) of \(sharing.slots.formatted()) blocks reused · \(saved) payload saved")
                        .monospacedDigit()
                    Text("Only identical blocks within one volume share space. Savings exclude journals and metadata.")
                        .foregroundStyle(.secondary)
                }
                .font(.callout)
            } else if state.canMount && state.sharedBlocks == true && verification != .failed {
                Text("Choose Verify to measure how much space identical blocks share on this volume.")
                    .font(.callout).foregroundStyle(.secondary)
            } else if state.cleanupPending != true && state.storageError == nil {
                Text("Refresh while mounted to compare APFS usage with physical storage.")
                    .font(.callout).foregroundStyle(.secondary)
            }
        }
        .padding(16)
        .background(.background, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(.separator, lineWidth: 0.5))
    }

    private func amount(_ title: String, _ value: Int64, tint: Color) -> some View {
        HStack {
            Text(title).frame(width: 102, alignment: .leading)
            ProgressView(value: min(Double(value) / Double(state.capacityBytes), 1))
                .tint(tint).accessibilityLabel(title)
            Text(format(value)).monospacedDigit().frame(width: 105, alignment: .trailing)
        }
    }

    private func format(_ bytes: Int64) -> String {
        let labels = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
        var units = 0
        var number = Double(bytes)
        while number >= 1024 && units < labels.count - 1 {
            units += 1
            number /= 1024
        }
        return number.formatted(.number.precision(.fractionLength(0...2))) + " " + labels[units]
    }
}

struct CopyButton: View {
    let label: String
    let value: String
    @State private var copied = false

    var body: some View {
        Button(copied ? "Copied" : label) {
            NSPasteboard.general.clearContents()
            copied = NSPasteboard.general.setString(value, forType: .string)
        }
        .task(id: copied) {
            if copied {
                try? await Task.sleep(for: .seconds(2))
                copied = false
            }
        }
        .help(value)
    }
}
