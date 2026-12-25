import MiniSkydiveKit
import SwiftUI

struct HistoryWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("Session Runs (\(vm.tasks.count))")
                    .font(.system(size: 13, weight: .semibold))
                Spacer()
                if vm.tasks.contains(where: { !$0.isActive }) {
                    Button("Clear Finished") {
                        vm.clearCompletedTasks()
                    }
                    .buttonStyle(MSSecondaryButtonStyle())
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 10)

            Divider()

            if vm.tasks.isEmpty {
                ContentUnavailableView(
                    "No Session History Yet",
                    systemImage: "clock.arrow.circlepath",
                    description: Text("Speak or enter a request in the Floating Bar to see live tasks, memory recalls, bash runs, and execution notes here.")
                )
            } else {
                List(vm.tasks) { task in
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 8) {
                            Text(task.title)
                                .font(.system(size: 13.5, weight: .semibold))
                                .lineLimit(2)
                            Spacer()
                            if task.isActive {
                                Button("Stop") { vm.dismissTask(task) }
                                    .buttonStyle(.borderless)
                                    .foregroundStyle(MSDesign.rose)
                                    .font(.caption.weight(.semibold))
                            } else {
                                Button("Run Again") { vm.rerunTask(task) }
                                    .buttonStyle(.borderless)
                                    .foregroundStyle(MSDesign.indigo)
                                    .font(.caption.weight(.semibold))
                            }
                            Text(task.state.uppercased())
                                .font(.system(size: 10, weight: .bold, design: .monospaced))
                                .padding(.horizontal, 8)
                                .padding(.vertical, 2)
                                .background(Capsule().fill(badgeColor(task.state).opacity(0.16)))
                                .foregroundStyle(badgeColor(task.state))
                        }

                        if !task.notes.isEmpty {
                            VStack(alignment: .leading, spacing: 3) {
                                ForEach(Array(task.notes.enumerated()), id: \.offset) { _, note in
                                    Text("• \(note)")
                                        .font(.system(size: 12))
                                        .foregroundStyle(.secondary)
                                        .textSelection(.enabled)
                                }
                            }
                        }
                    }
                    .padding(.vertical, 4)
                }
            }
        }
        .frame(minWidth: 500, minHeight: 420)
    }

    private func badgeColor(_ state: String) -> Color {
        switch state {
        case "active": return MSDesign.sky
        case "done": return MSDesign.emerald
        default: return MSDesign.amber
        }
    }
}
