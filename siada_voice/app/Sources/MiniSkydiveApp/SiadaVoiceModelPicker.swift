import MiniSkydiveKit
import SwiftUI

struct SiadaVoiceModelPicker: View {
    @Binding var selection: String
    let wsURL: URL

    @State private var isOpen = false
    private let followLabel = "跟随 Siada CLI 当前模型"

    var body: some View {
        Button {
            isOpen.toggle()
        } label: {
            HStack(spacing: 6) {
                Text(selection.isEmpty ? followLabel : selection)
                    .lineLimit(1)
                    .truncationMode(.middle)
                Image(systemName: "chevron.up.chevron.down")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .help(selection.isEmpty ? followLabel : selection)
        .popover(isPresented: $isOpen, arrowEdge: .bottom) {
            SiadaVoiceModelList(wsURL: wsURL, selection: selection, followLabel: followLabel) { model in
                selection = model
                isOpen = false
            }
        }
    }
}

private struct SiadaVoiceModelList: View {
    let wsURL: URL
    let selection: String
    let followLabel: String
    let select: (String) -> Void

    @State private var query = ""
    @State private var catalogue: Result<[String], Error>?
    @FocusState private var searchFocused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            TextField("搜索模型…", text: $query)
                .textFieldStyle(.roundedBorder)
                .focused($searchFocused)
            row(followLabel, model: "")
            Divider()
            switch catalogue {
            case .none:
                ProgressView("正在读取模型列表…")
                    .controlSize(.small)
            case .failure(let error):
                Text(error.localizedDescription)
                    .font(.callout)
                    .foregroundStyle(.secondary)
                Button("重试") { Task { await loadCatalogue() } }
            case .success(let models):
                let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
                let matches = term.isEmpty ? models : models.filter { $0.localizedCaseInsensitiveContains(term) }
                if matches.isEmpty {
                    Text(models.isEmpty ? "当前模型目录没有可选视觉模型。" : "没有匹配的模型。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                } else {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 2) {
                            ForEach(matches, id: \.self) { model in
                                row(model, model: model)
                            }
                        }
                    }
                    .frame(maxHeight: 250)
                }
            }
        }
        .padding(12)
        .frame(width: 340, alignment: .leading)
        .task {
            searchFocused = true
            await loadCatalogue()
        }
    }

    private func loadCatalogue() async {
        catalogue = nil
        do {
            catalogue = .success(try await SkydiveSessionClient.fetchSiadaModels(wsURL: wsURL))
        } catch {
            if !Task.isCancelled {
                catalogue = .failure(error)
            }
        }
    }

    private func row(_ title: String, model: String) -> some View {
        Button {
            select(model)
        } label: {
            HStack {
                Text(title).lineLimit(1).truncationMode(.middle)
                Spacer()
                if selection == model {
                    Image(systemName: "checkmark")
                        .foregroundStyle(.tint)
                }
            }
            .padding(.vertical, 4)
            .padding(.horizontal, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(.borderless)
        .help(title)
        .accessibilityAddTraits(selection == model ? .isSelected : [])
    }
}