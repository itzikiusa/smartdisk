import SwiftUI

/// A nil selection follows the extension even if the current default matches
/// an explicit choice. Both forms use the same wording and keyboard controls.
struct DeduplicationPicker: View {
    @Binding var selection: Bool?
    let defaultValue: Bool?

    private var automatic: String {
        guard let defaultValue else { return "Automatic" }
        return defaultValue ? "Automatic · On" : "Automatic · Off"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            Picker("Deduplication", selection: $selection) {
                Text(automatic).tag(nil as Bool?)
                Text("On").tag(Optional(true))
                Text("Off").tag(Optional(false))
            }
            .pickerStyle(.segmented).labelsHidden()
            .accessibilityLabel("Deduplication")
            .help("Automatic uses the extension’s default. This setting applies to the entire volume.")
            Text("When on, identical blocks share space within one volume. Checking for matches uses CPU time.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }
}
