import AppKit
import SmartDiskEngine
import SwiftUI

@main
struct SmartDiskApp: App {
    var body: some Scene {
        Window(Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String ?? "SmartDisk", id: "main") {
            WorkspaceView()
        }
        .defaultSize(width: 978, height: 610)
        .windowResizability(.contentMinSize)
    }
}

@MainActor
struct WorkspaceView: View {
    @State private var library: VolumeLibrary
    @State private var rulebook: RuleLibrary
    @State private var preview = PreviewSession()
    @State private var preset: StoragePolicy?
    @AppStorage(BuildPlacement.Preference.enabled) private var preference = ""
    @Environment(\.scenePhase) private var phase

    init(library: VolumeLibrary = VolumeLibrary(), rulebook: RuleLibrary = RuleLibrary()) {
        _library = State(initialValue: library)
        _rulebook = State(initialValue: rulebook)
    }

    private var selection: Binding<Screen?> {
        Binding(get: { library.screen }, set: {
            guard let next = $0, !library.busy, library.screen != next else { return }
            preset = nil
            library.show(next)
        })
    }

    private func createVolume(_ policy: StoragePolicy) {
        preset = policy
        library.show(.newVolume)
    }

    var body: some View {
        NavigationSplitView {
            List(selection: selection) {
                Section("Workspace") {
                    if #available(macOS 26, *) {
                        Label("New volume", systemImage: "plus.circle").tag(Screen.newVolume)
                    }
                    Label("Storage rules", systemImage: "slider.horizontal.3").tag(Screen.rules)
                    Label("Storage preview", systemImage: "magnifyingglass").tag(Screen.preview)
                }
                if #available(macOS 26, *), !library.locations.isEmpty {
                    Section("Saved volumes") {
                        ForEach(library.locations, id: \.self) { path in
                            Label(URL(fileURLWithPath: path).lastPathComponent, systemImage: "externaldrive")
                                .lineLimit(1).truncationMode(.middle)
                                .help(path).tag(Screen.volume(path))
                        }
                    }
                }
            }
            .listStyle(.sidebar)
            .safeAreaInset(edge: .bottom) {
                if #available(macOS 26, *) {
                    Button(action: chooseStore) {
                        Label("Open volume…", systemImage: "folder")
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .keyboardShortcut("o", modifiers: [.command, .shift])
                    .help("Choose an existing SmartDisk storage folder")
                    .padding(12)
                } else {
                    Text("Mounted volumes require macOS 26 or later.").font(.callout)
                        .foregroundStyle(.secondary).padding()
                }
            }
            .navigationSplitViewColumnWidth(min: 174, ideal: 202, max: 300)
            .disabled(library.busy)
        } detail: {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    if let error = library.failure {
                        HStack(alignment: .top) {
                            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                            Text(error).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                            Button("Dismiss", systemImage: "xmark", action: library.dismissError)
                                .labelStyle(.iconOnly).buttonStyle(.plain).help("Dismiss error")
                        }
                        .padding(12).background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
                    }
                    Group {
                        switch library.screen {
                        case .rules:
                            RuleSettingsView(book: rulebook, preference: $preference, createVolume: createVolume)
                        case .preview:
                            if let rules = rulebook.current {
                                InspectorView(preference: $preference, session: preview, rules: rules,
                                              locations: library.locations, createVolume: createVolume)
                            } else {
                                Label("Review the saved rules before scanning.", systemImage: "exclamationmark.triangle")
                                Button("Storage rules") { library.show(.rules) }
                            }
                        case .newVolume:
                            NewVolumeView(library: library, preference: $preference, preset: preset).id(preset)
                        case let .volume(path):
                            VolumeDetails(library: library, path: path, preference: $preference).id(path)
                        }
                    }
                    .disabled(library.busy)
                }
                .frame(maxWidth: 850, alignment: .leading).padding(24)
                .frame(maxWidth: .infinity)
            }
            .frame(minWidth: 720, minHeight: 480)
            .safeAreaInset(edge: .bottom) {
                if let operation = library.operation {
                    HStack {
                        ProgressView().controlSize(.small)
                        Text(operation)
                        Spacer()
                    }
                    .padding(16).background(.bar)
                }
            }
        }
        .onAppear {
            if case let .volume(path) = library.screen { library.refresh(path) }
        }
        .onChange(of: phase) { _, current in
            if current == .active { library.refreshMountedVolume() }
        }
        .onChange(of: preference) { preview.clear() }
        .onChange(of: rulebook.current) { preview.clear() }
    }

    private func chooseStore() {
        let panel = NSOpenPanel()
        panel.title = "Open SmartDisk volume"
        panel.message = "Choose the storage folder created by SmartDisk."
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        if FileManager.default.fileExists(atPath: VolumeLocation.home.path) {
            panel.directoryURL = VolumeLocation.home
        }
        if panel.runModal() == .OK, let url = panel.url { library.open(url) }
    }
}
