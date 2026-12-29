import Foundation
import Observation
import SmartDiskEngine
import SmartDiskKit

enum SmartDiskExtensions {
    static let all = Array(Registry.standard.extensions.reversed())
    static func enabled(in preference: String) -> Set<String> {
        Set(preference.split(separator: ",").map(String.init)).intersection(all.map(\.id))
    }

    static func suggestedID(in preference: String) -> String {
        let choices = enabled(in: preference)
        if choices.isEmpty || choices.contains("builds") { return "builds" }
        return all.first { choices.contains($0.id) }?.id ?? all.first?.id ?? ""
    }

    static func changing(_ preference: String, id: String, to value: Bool) -> String {
        var updated = enabled(in: preference)
        if value { updated.insert(id) } else { updated.remove(id) }
        return updated.sorted().joined(separator: ",")
    }
}

/// Keep Automatic distinct from a specific choice, even when both resolve
/// to the same value. Only Automatic follows subsequent extension changes.
struct VolumeCreation {
    static let blockSizesKiB = [4, 8, 16, 32, 64, 128]
    var extensionID: String
    var codec: Codec?
    var blockKiB: Int?
    var deduplicate: Bool?

    init(preference: String, preset: StoragePolicy? = nil, deduplicate: Bool? = nil) {
        extensionID = preset?.extensionID ?? SmartDiskExtensions.suggestedID(in: preference)
        codec = preset?.codec
        self.deduplicate = deduplicate ?? preset?.deduplicateOverride
        // An invalid rule must never silently round to a valid, different block size.
        blockKiB = preset.map { $0.blockBytes.isMultiple(of: 1024) ? $0.blockBytes / 1024 : 0 }
    }

    var choice: (any StorageExtension)? {
        SmartDiskExtensions.all.first { $0.id == extensionID && $0.volumeID != nil }
    }
    var effectiveCodec: Codec? { codec ?? choice?.codec }
    var effectiveBlockKiB: Int? { blockKiB ?? choice.map { $0.blockBytes / 1024 } }
    var effectiveDeduplication: Bool? { deduplicate ?? choice?.sharesBlocks }
    var supported: Bool {
        guard choice != nil, let effectiveBlockKiB else { return false }
        return effectiveCodec?.isAvailable == true && Self.blockSizesKiB.contains(effectiveBlockKiB)
    }
}

enum VolumeLocation {
    static var home: URL {
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support")
        return support.appendingPathComponent("SmartDisk/Volumes", isDirectory: true)
    }

    static let sizes = [8, 32, 128, 256, 512]

    static func suggestedSize(for extensionID: String) -> Int {
        ["builds", "go", "rust"].contains(extensionID) ? 128 : 32
    }

    static func validName(_ name: String) -> Bool {
        !name.isEmpty && name.utf8.count <= 120 && !name.hasPrefix(".") &&
            name == name.trimmingCharacters(in: .whitespacesAndNewlines) &&
            name.rangeOfCharacter(from: .controlCharacters.union(.init(charactersIn: "/:"))) == nil
    }

    static func runPrefix(helper: String, store: String, caches: LanguageCachePlan? = nil) -> String {
        "\(shellQuote(helper)) run \(shellQuote(store))\(cacheOptions(caches)) --"
    }

    static func buildPrefix(helper: String, artifact: String, caches: LanguageCachePlan? = nil) -> String {
        "\(shellQuote(helper)) run-build --saved \(shellQuote(artifact))\(cacheOptions(caches)) --"
    }

    private static func cacheOptions(_ caches: LanguageCachePlan?) -> String {
        guard let flags = caches?.flags else { return "" }
        return " " + flags
    }

    private static func shellQuote(_ path: String) -> String {
        "'" + path.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}

enum Screen: Hashable {
    case preview, rules, newVolume, volume(String)
}

@Observable
@MainActor
final class VolumeLibrary {
    enum Verification: Equatable { case passed, failed }

    private let client: VolumeClient
    private let defaults: UserDefaults
    private static let savedKey = BuildPlacement.Preference.stores
    private(set) var locations: [String]
    private(set) var screen: Screen
    private(set) var status: VolumeStatus?
    private(set) var verification: Verification?
    private(set) var exportedImage: URL?
    private(set) var operation: String?
    @ObservationIgnored private(set) var inFlight: Task<Void, Never>?
    private(set) var failure: String?
    var busy: Bool { operation != nil }
    var canMount: Bool { status?.canMount == true && verification != .failed }

    init(client: VolumeClient = VolumeClient(), defaults: UserDefaults = .standard) {
        self.client = client
        self.defaults = defaults
        let saved = defaults.stringArray(forKey: Self.savedKey) ?? []
        self.locations = saved
        if #available(macOS 26, *) {
            self.screen = saved.first.map(Screen.volume) ?? .newVolume
        } else {
            self.screen = .preview
        }
    }

    func show(_ screen: Screen) {
        guard !busy, self.screen != screen else { return }
        self.screen = screen
        failure = nil
        status = nil
        verification = nil
        exportedImage = nil
        if case let .volume(path) = screen { refresh(path) }
    }

    func refresh(_ path: String) {
        guard !busy, screen == .volume(path) else { return }
        perform("Checking volume…") {
            if self.status?.cleanupPending != true && self.status?.storageError == nil { self.status = nil }
            self.status = try await self.client.run(.status, in: URL(fileURLWithPath: path))
            self.verification = nil
        }
    }

    /// A build can finish or fail while Terminal is in front. Recheck the
    /// selected live volume on return, preserving any errors awaiting action.
    func refreshMountedVolume() {
        guard failure == nil, let status, status.accessible,
              screen == .volume(status.path) else { return }
        refresh(status.path)
    }

    func open(_ store: URL) {
        perform("Opening volume…") {
            let state = try await self.client.run(.status, in: store)
            self.remember(state)
        }
    }

    func create(in folder: URL, name: String, extensionID: String, gib: Int,
                codec: Codec? = nil, blockKiB: Int? = nil, deduplicate: Bool? = nil) {
        guard VolumeLocation.validName(name), VolumeLocation.sizes.contains(gib),
              SmartDiskExtensions.all.contains(where: { $0.id == extensionID && $0.volumeID != nil }) else { return }
        let store = folder.appendingPathComponent(name, isDirectory: true)
        perform("Creating volume…") {
            let action = VolumeAction.create(extensionID: extensionID, gib: gib, codec: codec,
                                             blockKiB: blockKiB, deduplicate: deduplicate)
            let state = try await self.client.run(action, in: store)
            // Keep a successfully created store even if the first mount fails.
            self.remember(state)
            guard state.id == extensionID, codec == nil || state.codec == codec?.name,
                  blockKiB == nil || state.blockBytes == blockKiB.map({ Int64($0) * 1024 }),
                  deduplicate == nil || state.sharedBlocks == deduplicate else {
                throw VolumeError(message: "The new volume’s settings differ from your selection. Review them before mounting.")
            }
            if state.canMount {
                self.operation = "Mounting volume…"
                try await self.changeMount(state)
            }
        }
    }

    func toggleMount() {
        guard let status, status.needsEject || canMount else { return }
        perform(status.needsEject ? "Ejecting volume…" : "Mounting volume…") {
            try await self.changeMount(status)
        }
    }

    func verify() {
        guard let status, !status.needsEject else { return }
        let store = URL(fileURLWithPath: status.path)
        perform("Verifying stored blocks…") {
            self.verification = nil
            do {
                let checked = try await self.client.run(.verify, in: store)
                guard checked.canMount, status.verificationRequired != true || checked.verificationRequired == false else {
                    throw VolumeError(message: "SmartDisk couldn’t confirm that verification finished.")
                }
                self.status = checked
                self.verification = .passed
            } catch {
                self.status = (try? await self.client.run(.status, in: store)) ?? status
                self.verification = .failed
                throw error
            }
        }
    }

    func export(to destination: URL) {
        guard let status, status.canExport else { return }
        let store = URL(fileURLWithPath: status.path)
        perform("Verifying and exporting recovery image…") {
            do {
                self.status = try await self.client.run(.export(destination), in: store)
                self.verification = .passed
                self.exportedImage = destination
            } catch {
                // The helper may have detected a damaged block during its offline check.
                self.status = try? await self.client.run(.status, in: store)
                if self.verification == .passed { self.verification = nil }
                throw error
            }
        }
    }

    func dismissError() { failure = nil }

    func forgetLocation(_ path: String) {
        guard !busy, screen == .volume(path), status?.needsEject != true else { return }
        locations.removeAll { $0 == path }
        defaults.set(locations, forKey: Self.savedKey)
        show(.newVolume)
    }

    private func changeMount(_ previous: VolumeStatus) async throws {
        verification = nil
        let root = URL(fileURLWithPath: previous.path)
        do {
            let updated = try await client.run(previous.needsEject ? .eject : .mount, in: root)
            guard updated.needsEject != previous.needsEject || updated.cleanupPending == true else {
                throw VolumeError(message: "The volume didn’t change state. Check its status and try again.")
            }
            status = updated
        } catch {
            // A busy volume stays mounted. Never force a detach after a failed request.
            let refreshed = try? await client.run(.status, in: root)
            status = refreshed ?? (previous.cleanupPending == true || previous.storageError != nil ? previous : nil)
            throw error
        }
    }

    private func remember(_ state: VolumeStatus) {
        verification = nil
        if !locations.contains(state.path) {
            locations.insert(state.path, at: 0)
            defaults.set(locations, forKey: Self.savedKey)
        }
        screen = .volume(state.path)
        status = state
    }

    private func perform(_ message: String, action: @escaping @MainActor () async throws -> Void) {
        guard !busy else { return }
        failure = nil
        exportedImage = nil
        operation = message
        inFlight = Task {
            defer { operation = nil; inFlight = nil }
            do { try await action() }
            catch { failure = error.localizedDescription }
        }
    }
}
