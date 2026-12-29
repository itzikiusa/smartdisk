import SwiftUI

/// A language-specific volume offers only its own tool. Generic build volumes
/// keep the unflagged invocation when targeting the current volume directly.
struct LanguageCachePlan: Equatable {
    enum Tool: String, CaseIterable {
        case rust, go
        var title: String { self == .rust ? "Cargo" : "Go" }
        var artifact: String { self == .rust ? "target/example.rlib" : "go-build/example.a" }
        var command: String { self == .rust ? "cargo build" : "go build ./..." }
    }

    enum Scope: String, CaseIterable {
        case build = "Build only", downloads = "Downloads only", both = "Both"
    }

    let profile: String
    let tool: Tool
    private var selectedScope: Scope?
    var scope: Scope? {
        get {
            if let selectedScope { return selectedScope }
            guard profile != "builds" else { return nil }
            return tool == .go ? .both : .build
        }
        set { selectedScope = newValue }
    }

    init?(profile: String, tool: Tool? = nil) {
        self.profile = profile
        if profile == "builds" {
            self.tool = tool ?? .rust
        } else {
            guard let required = Tool(rawValue: profile), tool == nil || tool == required else { return nil }
            self.tool = required
        }
    }

    var flags: String? {
        guard let scope else { return nil }
        let value: String = switch scope {
        case .build: "build"
        case .downloads: tool == .go ? "modules" : "home"
        case .both: "both"
        }
        return "--\(tool.rawValue)-caches \(value)"
    }

    /// An unflagged rule can pick a different language or redirect Go downloads
    /// to a dedicated volume. Pin the tool and original build-only intent.
    var forRules: Self {
        var selected = self
        if selected.scope == nil { selected.scope = .build }
        return selected
    }

    func command(helper: String, store: String, useRules: Bool) -> String {
        let prefix = useRules
            ? VolumeLocation.buildPrefix(helper: helper, artifact: tool.artifact, caches: forRules)
            : VolumeLocation.runPrefix(helper: helper, store: store, caches: self)
        return "\(prefix) \(tool.command)"
    }

    var isolatesCargoHome: Bool { tool == .rust && (scope == .downloads || scope == .both) }

    var guidance: String {
        switch (tool, scope) {
        case (_, nil):
            "Each Cargo checkout gets separate build folders. Go projects share a build cache. Downloads stay in their usual locations."
        case (.go, .build?):
            "Go projects share the build cache (GOCACHE). Module downloads stay in their usual location."
        case (.go, .downloads?):
            "Go projects share downloaded modules (GOMODCACHE). The usual build cache stays in use."
        case (.go, .both?):
            "Go projects share the build cache (GOCACHE) and downloaded modules (GOMODCACHE)."
        case (.rust, .downloads?):
            "Cargo keeps build outputs in their usual location."
        case (.rust, .build?), (.rust, .both?):
            "Each checkout gets separate output and intermediate folders (CARGO_TARGET_DIR and CARGO_BUILD_BUILD_DIR)."
        }
    }
}

@MainActor
struct LanguageCacheControls: View {
    let volume: VolumeStatus
    @Binding var choice: LanguageCachePlan?
    @Binding var useRules: Bool

    private var active: LanguageCachePlan? {
        let plan = choice?.profile == volume.id ? choice : LanguageCachePlan(profile: volume.id)
        return useRules ? plan?.forRules : plan
    }

    var body: some View {
        if volume.accessible, let plan = active {
            VStack(alignment: .leading, spacing: 9) {
                HStack(spacing: 12) {
                    Text("Build from Terminal").font(.headline)
                    Spacer()
                    if plan.profile == "builds" {
                        Picker("Tool", selection: Binding(get: { plan.tool }, set: {
                            choice = LanguageCachePlan(profile: "builds", tool: $0)
                        })) {
                            ForEach(LanguageCachePlan.Tool.allCases, id: \.self) { tool in
                                Text(tool.title).tag(tool)
                            }
                        }
                        .pickerStyle(.segmented).fixedSize()
                    }
                    Picker("Cache on volume", selection: Binding(get: { plan.scope }, set: { scope in
                        var updated = plan
                        updated.scope = scope
                        choice = updated
                    })) {
                        if plan.profile == "builds" && !useRules {
                            Text("Default").tag(nil as LanguageCachePlan.Scope?)
                        }
                        ForEach(LanguageCachePlan.Scope.allCases, id: \.self) { scope in
                            Text(scope.rawValue).tag(Optional(scope))
                        }
                    }
                    .fixedSize()
                }
                Text(plan.guidance).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                if plan.isolatesCargoHome {
                    Label {
                        Text("The isolated CARGO_HOME starts empty. Projects share registry and Git downloads here. Existing global Cargo settings and credentials aren’t copied, and dependencies may download again.")
                            .fixedSize(horizontal: false, vertical: true)
                    } icon: { Image(systemName: "exclamationmark.triangle").foregroundStyle(.orange) }
                    .font(.callout)
                }
                Toggle("Choose a mounted volume using storage rules", isOn: $useRules)
                    .toggleStyle(.checkbox)
                if useRules {
                    Text("Rules match \(plan.tool.artifact) in the project folder. The command needs exactly one compatible mounted volume.")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                if let helper = VolumeClient().executable {
                    let command = plan.command(helper: helper.path, store: volume.path, useRules: useRules)
                    HStack {
                        Text(command).font(.system(.callout, design: .monospaced))
                            .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 0)
                        CopyButton(label: "Copy command", value: command).id(command)
                    }
                }
                let folder = plan.tool == .rust ? "project root" : "Go module folder"
                let sharing = volume.sharedBlocks == true
                    ? " Identical blocks automatically share space within one volume." : ""
                Text("Run from the \(folder).\(sharing)")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}
