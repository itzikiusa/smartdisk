import SwiftUI

@main
struct SmartDiskApp: App {
    var body: some Scene {
        Window("SmartDisk", id: "main") {
            InspectorView()
        }
        .windowResizability(.contentSize)
    }
}
