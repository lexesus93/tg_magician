import SwiftUI
import AppKit

struct ContentView: View {
    @StateObject private var runner = CommandRunner()
    @StateObject private var avatarStore = AvatarStore()
    @StateObject private var previewStore = DialogPreviewStore()
    @StateObject private var previewPopover = PreviewPopoverManager()

    private enum ConnState: Equatable {
        case idle
        case checking
        case ok
        case fail(String)
    }

    private enum AppTab: String, CaseIterable, Identifiable {
        case channel = "Channel"
        case output = "Output"
        case commands = "Commands"
        case settings = "Settings"

        var id: String { rawValue }
    }

    @State private var selectedTab: AppTab = .channel

    @AppStorage("projectPath") private var projectPath: String = ""
    @AppStorage("envPath") private var envPath: String = ""
    @AppStorage("venvActivatePath") private var venvActivatePath: String = ""

    @State private var envLines: [EnvLine] = []
    @State private var envLoaded: Bool = false
    @State private var envLoadError: String?
    @State private var didSyncFlowsOnStart: Bool = false

    @State private var ingestLimitChats: String = "10"
    @State private var ingestLoginMethod: String = "code" // code|qr

    @State private var retrieveQuery: String = ""
    @State private var askQuestion: String = ""

    // Потоки/каталог (через catalog-json)
    @State private var catalogRawJSON: String = ""
    @State private var catalogError: String?
    @State private var flows: [(id: Int, name: String, dialogIds: [Int], pipelineKey: String, pipelineTitle: String?, collection: String?)] = []
    @State private var pipelines: [(key: String, title: String, description: String?)] = []
    @State private var defaultPipelineKey: String = ""
    @AppStorage("selectedFlowId") private var selectedFlowIdStorage: Int = 0
    @State private var pendingCatalogReloadAfterCommand: Bool = false
    @State private var pendingSelectFlowNameAfterReload: String?
    @State private var pendingKbReportReloadAfterCommand: Bool = false
    @State private var pendingKbReportFlowNameAfterReload: String?

    @State private var isFlowEditorPresented: Bool = false
    @State private var flowEditorMode: FlowEditorMode = .create
    @State private var flowEditorDraftName: String = ""
    @State private var flowEditorFlowId: Int = 0
    @State private var flowEditorPipelineKey: String = ""
    @State private var flowEditorOriginalPipelineKey: String = ""
    @State private var flowEditorTab: FlowEditorTab = .settings
    @State private var flowEditorCompactDialogs: Bool = true
    @State private var hoveredFlowEditorDialogId: Int? = nil
    @State private var previewDialogId: Int? = nil
    @State private var kbReport: (chunks: Int, summaries: Int, facts: Int, qa: Int)?
    @State private var kbReportError: String?
    @State private var isResetKbCursorConfirmPresented: Bool = false
    @State private var resetKbCursorFlowName: String?
    @State private var isResetIngestCursorConfirmPresented: Bool = false
    @State private var resetIngestCursorFlowName: String?

    @State private var isDeleteFlowConfirmPresented: Bool = false
    @State private var deleteFlowId: Int = 0
    @State private var dialogs: [(id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] = []
    @State private var folders: [(id: Int, title: String, dialogIds: [Int])] = []
    @State private var selectedDialogIds: Set<Int> = []
    @State private var expandedFolderIds: Set<Int> = []
    @State private var expandedOtherDialogs: Bool = true

    @State private var llmConn: ConnState = .idle
    @State private var qdrantConn: ConnState = .idle
    @State private var embeddingsConn: ConnState = .idle
    @State private var flowLogLinesCount: Int = 30

    var body: some View {
        VStack(spacing: 0) {
            topBar
            Divider()
            tabContent
        }
        .frame(minWidth: 980, minHeight: 640)
        .onAppear {
            // Дублируем "bring to front" уже на уровне View — это срабатывает позже,
            // когда окно точно создано (иногда AppDelegate вызывается слишком рано).
            NSApp.setActivationPolicy(.regular)
            NSApp.activate(ignoringOtherApps: true)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) {
                NSApp.activate(ignoringOtherApps: true)
                NSApp.windows.first?.makeKeyAndOrderFront(nil)
            }

            // При запуске из Xcode текущая директория обычно DerivedData/Build, поэтому
            // не пытаемся вычислять проект из cwd. Если путей ещё нет — пробуем
            // стандартный путь ~/Projects/tg-magician.
            if projectPath.isEmpty {
                let home = FileManager.default.homeDirectoryForCurrentUser
                let candidate = home.appendingPathComponent("Projects/tg-magician").path
                if FileManager.default.fileExists(atPath: candidate) {
                    projectPath = candidate
                }
            }
            if envPath.isEmpty, !projectPath.isEmpty {
                envPath = URL(fileURLWithPath: projectPath).appendingPathComponent(".env").path
            }
            if venvActivatePath.isEmpty, !projectPath.isEmpty {
                venvActivatePath = URL(fileURLWithPath: projectPath).appendingPathComponent(".venv/bin/activate").path
            }
            loadEnv()
            if !didSyncFlowsOnStart, !projectPath.isEmpty, !venvActivatePath.isEmpty {
                didSyncFlowsOnStart = true
                pendingCatalogReloadAfterCommand = true
                runPython("python -m tg_magician flow-sync-qdrant")
            }
        }
        .onChange(of: runner.isRunning) { running in
            if !running, pendingCatalogReloadAfterCommand {
                pendingCatalogReloadAfterCommand = false
                loadCatalog()
            }
            if !running, pendingKbReportReloadAfterCommand {
                pendingKbReportReloadAfterCommand = false
                if let name = pendingKbReportFlowNameAfterReload {
                    pendingKbReportFlowNameAfterReload = nil
                    loadKbReport(flowName: name)
                }
            }
        }
    }

    private enum FlowEditorMode: Equatable {
        case create
        case edit(flowId: Int)
    }

    private enum FlowEditorTab: String, CaseIterable, Identifiable {
        case settings = "Настройки"
        case pipeline = "Пайплайн"

        var id: String { rawValue }
    }

    private var topBar: some View {
        HStack {
            Text("TG-MAGICIAN UI")
                .font(.headline)
            Spacer()
            Picker("", selection: $selectedTab) {
                ForEach(AppTab.allCases) { t in
                    Text(t.rawValue).tag(t)
                }
            }
            .pickerStyle(.segmented)
            .controlSize(.small)
            .frame(maxWidth: 520)
            Spacer()
            if let s = progressSummary {
                Text(s)
                    .font(.caption)
                    .foregroundColor(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .frame(maxWidth: 420, alignment: .trailing)
            }
            if runner.isRunning {
                Text("Running…")
                Button("Stop") { runner.stop() }
            } else if let code = runner.lastExitCode {
                Text("Exit: \(code)")
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .frame(height: 44)
    }

    private var progressSummary: String? {
        guard runner.isRunning else { return nil }
        guard runner.progressStage != nil || runner.progressMessage != nil else { return nil }
        var parts: [String] = []
        if let stage = runner.progressStage, !stage.isEmpty {
            parts.append("Progress: \(stage)")
        }
        if let done = runner.progressDone {
            if let total = runner.progressTotal {
                parts.append("\(done)/\(total)")
            } else {
                parts.append("\(done)")
            }
        }
        if let msg = runner.progressMessage, !msg.isEmpty {
            parts.append("— \(msg)")
        }
        return parts.isEmpty ? nil : parts.joined(separator: " ")
    }

    private var isIngestFlowRunning: Bool {
        guard runner.isRunning else { return false }
        return runner.currentCommand?.contains("ingest-flow") == true
    }

    @ViewBuilder
    private var tabContent: some View {
        switch selectedTab {
        case .channel:
            channelsTab
        case .output:
            outputTab
        case .commands:
            commandsTab
        case .settings:
            settingsTab
        }
    }

    private var settingsTab: some View {
        VStack(alignment: .leading, spacing: 12) {
            GroupBox("Проверка соединений") {
                VStack(alignment: .leading, spacing: 10) {
                    connectionRow(title: "LLM", baseUrl: envValue("VLLM_BASE_URL"), state: llmConn) {
                        checkLLM()
                    }
                    connectionRow(title: "Qdrant", baseUrl: envValue("QDRANT_URL"), state: qdrantConn) {
                        checkQdrant()
                    }
                    connectionRow(title: "Embeddings", baseUrl: envValue("EMBEDDINGS_BASE_URL"), state: embeddingsConn) {
                        checkEmbeddings()
                    }
                    Divider()
                    HStack {
                        Button("Sync Qdrant Collections") {
                            pendingCatalogReloadAfterCommand = true
                            runPython("python -m tg_magician flow-sync-qdrant")
                        }
                        .disabled(runner.isRunning)
                        Text("Синхронизация коллекций потоков с Qdrant.")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                    if !envLoaded {
                        Text("Подсказка: сначала загрузите .env (Reload .env), чтобы UI увидел URL/ключи.")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                }
                .padding(8)
            }

            GroupBox("Paths") {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text("Project path")
                            .frame(width: 120, alignment: .leading)
                        TextField("/path/to/tg-magician", text: $projectPath)
                        Button("Browse…") { pickProjectFolder() }
                    }
                    HStack {
                        Text(".env path")
                            .frame(width: 120, alignment: .leading)
                        TextField("/path/to/.env", text: $envPath)
                        Button("Browse…") { pickEnvFile() }
                    }
                    HStack {
                        Text("venv activate")
                            .frame(width: 120, alignment: .leading)
                        TextField("/path/to/.venv/bin/activate", text: $venvActivatePath)
                        Button("Browse…") { pickActivateFile() }
                    }
                    HStack {
                        Button("Reload .env") { loadEnv() }
                        Button("Save .env") { saveEnv() }
                            .disabled(!envLoaded)
                    }
                }
                .padding(8)
            }

            GroupBox(".env editor") {
                if let err = envLoadError {
                    Text(err).foregroundColor(.red)
                }
                if envLoaded {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 6) {
                            ForEach($envLines) { $line in
                                if line.isKV {
                                    HStack {
                                        TextField("KEY", text: Binding(
                                            get: { line.key ?? "" },
                                            set: { line.key = $0 }
                                        ))
                                        .frame(width: 260)
                                        TextField("VALUE", text: Binding(
                                            get: { line.value ?? "" },
                                            set: { line.value = $0 }
                                        ))
                                    }
                                } else {
                                    Text(line.raw)
                                        .font(.system(.body, design: .monospaced))
                                        .foregroundColor(.secondary)
                                }
                            }
                        }
                        .padding(8)
                    }
                } else {
                    Text("Не удалось загрузить .env. Укажите путь и нажмите Reload.")
                        .foregroundColor(.secondary)
                        .padding(8)
                }
            }

            Spacer()
        }
        .padding(12)
    }

    private var commandsTab: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                GroupBox("Telegram") {
                    VStack(alignment: .leading, spacing: 8) {
                        // Каталог Telegram (быстрый snapshot из SQLite)
                        HStack {
                            Button("Sync dialogs/folders") {
                                // По умолчанию: больше прогресса, чаще коммитим, чтобы stop/resume работал.
                                runPython("python -m tg_magician sync-dialogs --commit-every 50 --progress-every 25")
                            }
                            Button("Load catalog") {
                                loadCatalog()
                            }
                            Spacer()
                        }
                        if let err = catalogError {
                            Text(err).foregroundColor(.red)
                        }
                        Text("Dialogs: \(dialogs.count), Folders: \(folders.count), Flows: \(flows.count)")
                            .foregroundColor(.secondary)

                        Divider()

                        Button("telegram-login") {
                            runPython("python -m tg_magician telegram-login")
                        }
                        HStack {
                            Text("ingest --limit-chats")
                            TextField("10", text: $ingestLimitChats).frame(width: 80)
                            Text(" --login ")
                            Picker("", selection: $ingestLoginMethod) {
                                Text("code").tag("code")
                                Text("qr").tag("qr")
                            }
                            .pickerStyle(.segmented)
                            Spacer()
                            Button("Run ingest") {
                                let lc = Int(ingestLimitChats) ?? 10
                                runPython("python -m tg_magician ingest --limit-chats \(lc) --login \(ingestLoginMethod)")
                            }
                        }
                    }
                    .padding(8)
                }

                GroupBox("Index / Search / Ask") {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Button("index") { runPython("python -m tg_magician index") }
                            Button("models") { runPython("python -m tg_magician models") }
                        }
                        Divider()
                        HStack {
                            Text("retrieve")
                            TextField("запрос", text: $retrieveQuery)
                            Button("Run") {
                                runPython("python -m tg_magician retrieve \"\(escape(retrieveQuery))\"")
                            }
                        }
                        HStack {
                            Text("ask")
                            TextField("вопрос", text: $askQuestion)
                            Button("Run") {
                                runPython("python -m tg_magician ask \"\(escape(askQuestion))\"")
                            }
                        }
                    }
                    .padding(8)
                }

                if let qr = runner.lastQRURL, !qr.isEmpty {
                    GroupBox("QR login") {
                        HStack(alignment: .top, spacing: 16) {
                            QRView(text: qr, size: 220)
                            VStack(alignment: .leading, spacing: 6) {
                                Text("Отсканируйте в Telegram: Settings → Devices → Link Desktop Device")
                                Text(qr)
                                    .font(.system(.caption, design: .monospaced))
                                    .textSelection(.enabled)
                            }
                            Spacer()
                        }
                        .padding(8)
                    }
                }
            }
            .padding(12)
        }
    }

    private var outputTab: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("Process output")
                    .font(.headline)
                Spacer()
                Button("Copy") { copyErrorContextToClipboard() }
                Button("Copy All") { copyAllOutputToClipboard() }
                Button("Clear Output") { runner.clear() }
            }
            ScrollView {
                Text(runner.output.isEmpty ? "—" : runner.output)
                    .font(.system(.body, design: .monospaced))
                    .frame(maxWidth: .infinity, alignment: .topLeading)
                    .textSelection(.enabled)
                    .padding(8)
            }
        }
        .padding(12)
    }

    private var channelsTab: some View {
        GeometryReader { geo in
            let outerPadding: CGFloat = 12
            let columnGap: CGFloat = 12
            let widths = channelColumnWidths(totalWidth: geo.size.width, outerPadding: outerPadding, columnGap: columnGap)
            let availableHeight = max(0, geo.size.height - outerPadding * 2)

            HStack(alignment: .top, spacing: 12) {
                // Левые 2/3: Потоки
                GroupBox(
                    label: HStack {
                        Text("Потоки")
                            .font(.headline)
                        Spacer()
                        Button {
                            flowEditorMode = .create
                            flowEditorFlowId = 0
                            flowEditorDraftName = ""
                            flowEditorPipelineKey = ""
                            flowEditorOriginalPipelineKey = ""
                            flowEditorTab = .settings
                            isFlowEditorPresented = true
                        } label: {
                            Image(systemName: "plus")
                        }
                        .help("Создать поток")
                        .buttonStyle(.borderless)
                    }
                ) {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 12) {
                            if flowsSortedByName.isEmpty {
                                Text("Потоков пока нет. Нажмите + чтобы создать.")
                                    .foregroundColor(.secondary)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(.top, 6)
                            } else {
                                ForEach(flowsSortedByName, id: \.id) { f in
                                    flowCard(flow: f)
                                }
                            }
                        }
                        .padding(8)
                    }
                }
                .frame(width: widths.left)
                .frame(height: availableHeight, alignment: .top)

                // Правая 1/3: Folders Dialogs
                GroupBox("Folders Dialogs") {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Button("Add selected to flow") {
                                guard let flowName = selectedFlowName else { return }
                                let ids = selectedDialogIds.sorted()
                                guard !ids.isEmpty else { return }
                                let cmds = ids.map { "python -m tg_magician flow-add \"\(escape(flowName))\" \($0)" }
                                pendingCatalogReloadAfterCommand = true
                                runPython(cmds.joined(separator: " && "))
                            }
                            Button("Remove selected from flow") {
                                guard let flowName = selectedFlowName else { return }
                                let ids = selectedDialogIds.sorted()
                                guard !ids.isEmpty else { return }
                                let cmds = ids.map { "python -m tg_magician flow-remove \"\(escape(flowName))\" \($0)" }
                                pendingCatalogReloadAfterCommand = true
                                runPython(cmds.joined(separator: " && "))
                            }
                            Spacer()
                            Button("Clear selection") { selectedDialogIds.removeAll() }
                        }

                        Divider()

                        // Дерево: папки (DisclosureGroup) → диалоги (Toggle)
                        // Плюс отдельная группа "Other dialogs" для диалогов, не входящих ни в одну папку.
                        List {
                            ForEach(foldersSorted, id: \.id) { f in
                                DisclosureGroup(
                                    isExpanded: Binding(
                                        get: { expandedFolderIds.contains(f.id) },
                                        set: { v in
                                            if v { expandedFolderIds.insert(f.id) } else { expandedFolderIds.remove(f.id) }
                                        }
                                    )
                                ) {
                                    let ds = dialogsForFolder(f)
                                    if ds.isEmpty {
                                        Text("—").foregroundColor(.secondary)
                                    } else {
                                        ForEach(ds, id: \.id) { d in
                                            Toggle(
                                                isOn: Binding(
                                                    get: { selectedDialogIds.contains(d.id) },
                                                    set: { v in
                                                        if v { selectedDialogIds.insert(d.id) } else { selectedDialogIds.remove(d.id) }
                                                    }
                                                )
                                            ) {
                                                dialogRow(d)
                                            }
                                        }
                                    }
                                } label: {
                                    HStack(spacing: 10) {
                                        Text(f.title.isEmpty ? "Folder \(f.id)" : f.title)
                                            .font(.headline)
                                        Text("(\(f.dialogIds.count))")
                                            .foregroundColor(.secondary)
                                        Spacer()
                                        Button("All") {
                                            for id in f.dialogIds { selectedDialogIds.insert(id) }
                                        }
                                        Button("None") {
                                            for id in f.dialogIds { selectedDialogIds.remove(id) }
                                        }
                                    }
                                }
                            }

                            if !otherDialogsSorted.isEmpty {
                                DisclosureGroup(isExpanded: $expandedOtherDialogs) {
                                    ForEach(otherDialogsSorted, id: \.id) { d in
                                        Toggle(
                                            isOn: Binding(
                                                get: { selectedDialogIds.contains(d.id) },
                                                set: { v in
                                                    if v { selectedDialogIds.insert(d.id) } else { selectedDialogIds.remove(d.id) }
                                                }
                                            )
                                        ) {
                                            dialogRow(d)
                                        }
                                    }
                                } label: {
                                    HStack(spacing: 10) {
                                        Text("Other dialogs")
                                            .font(.headline)
                                        Text("(\(otherDialogsSorted.count))")
                                            .foregroundColor(.secondary)
                                        Spacer()
                                        Button("All") {
                                            for d in otherDialogsSorted { selectedDialogIds.insert(d.id) }
                                        }
                                        Button("None") {
                                            for d in otherDialogsSorted { selectedDialogIds.remove(d.id) }
                                        }
                                    }
                                }
                            }
                        }
                        .frame(maxHeight: .infinity)
                    }
                    .padding(8)
                }
                .frame(width: widths.right)
                .frame(height: availableHeight, alignment: .top)
            }
            .frame(height: availableHeight, alignment: .top)
            .padding(outerPadding)
        }
        .onAppear { loadCatalog() }
        .sheet(isPresented: $isFlowEditorPresented) {
            flowEditorSheet
        }
        .alert("Удалить поток?", isPresented: $isDeleteFlowConfirmPresented) {
            Button("Удалить", role: .destructive) {
                let fid = deleteFlowId
                guard fid != 0 else { return }
                runPython("python -m tg_magician flow-delete-id \(fid)")
                pendingCatalogReloadAfterCommand = true
                // Если удалили выбранный — сбросим, после reload выберем первый.
                if selectedFlowIdStorage == fid {
                    selectedFlowIdStorage = 0
                }
            }
            Button("Отмена", role: .cancel) {}
        } message: {
            Text("Поток будет удалён вместе со списком привязанных диалогов.")
        }
    }

    private var dialogsById: [Int: (id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] {
        var m: [Int: (id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] = [:]
        for d in dialogs { m[d.id] = d }
        return m
    }

    private var foldersSorted: [(id: Int, title: String, dialogIds: [Int])] {
        folders.sorted { (a, b) in
            let at = a.title.isEmpty ? "Folder \(a.id)" : a.title
            let bt = b.title.isEmpty ? "Folder \(b.id)" : b.title
            return at.localizedCaseInsensitiveCompare(bt) == .orderedAscending
        }
    }

    private func dialogsForFolder(_ f: (id: Int, title: String, dialogIds: [Int])) -> [(id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] {
        let m = dialogsById
        let ds = f.dialogIds.compactMap { m[$0] }
        return ds.sorted { $0.title.localizedCaseInsensitiveCompare($1.title) == .orderedAscending }
    }

    private var otherDialogsSorted: [(id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] {
        let foldered = Set(folders.flatMap { $0.dialogIds })
        let ds = dialogs.filter { !foldered.contains($0.id) }
        return ds.sorted { $0.title.localizedCaseInsensitiveCompare($1.title) == .orderedAscending }
    }

    private func runPython(_ cmd: String) {
        guard !projectPath.isEmpty else {
            envLoadError = "Укажите Project path в Settings."
            return
        }
        guard !venvActivatePath.isEmpty else {
            envLoadError = "Укажите путь к .venv/bin/activate в Settings."
            return
        }
        let cwd = URL(fileURLWithPath: projectPath, isDirectory: true)
        // Запускаем в интерактивном шелле, активируем venv.
        let shell = "cd \"\(escapePath(projectPath))\" && source \"\(escapePath(venvActivatePath))\" && PYTHONUNBUFFERED=1 \(cmd)"
        runner.run(shellCommand: shell, cwd: cwd)
    }

    private func loadEnv() {
        envLoadError = nil
        do {
            guard !envPath.isEmpty else {
                envLoaded = false
                envLines = []
                envLoadError = "Укажите путь к .env в Settings."
                return
            }
            let url = URL(fileURLWithPath: envPath)
            let f = try EnvFile.load(from: url)
            envLines = f.lines
            envLoaded = true
        } catch {
            envLines = []
            envLoaded = false
            envLoadError = "Не удалось загрузить .env: \(error)"
        }
    }

    private func loadCatalog() {
        catalogError = nil
        guard !projectPath.isEmpty else {
            catalogError = "Укажите Project path в Settings."
            return
        }
        guard !venvActivatePath.isEmpty else {
            catalogError = "Укажите путь к .venv/bin/activate в Settings."
            return
        }

        // Запускаем python и получаем JSON snapshot, затем парсим локально.
        // Важно: не блокируем main thread (waitUntilExit / readDataToEndOfFile).
        let cwd = URL(fileURLWithPath: projectPath, isDirectory: true)
        let shell = "cd \"\(escapePath(projectPath))\" && source \"\(escapePath(venvActivatePath))\" && python -m tg_magician catalog-json"

        Task.detached(priority: .userInitiated) { [shell, cwd] in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/zsh")
            p.arguments = ["-lc", shell]
            p.currentDirectoryURL = cwd

            let outPipe = Pipe()
            let errPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe

            do {
                try p.run()
            } catch {
                await MainActor.run { self.catalogError = "Не удалось запустить catalog-json: \(error)" }
                return
            }

            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()

            if p.terminationStatus != 0 {
                let es = String(data: errData, encoding: .utf8) ?? ""
                await MainActor.run { self.catalogError = "catalog-json exit=\(p.terminationStatus). \(es)" }
                return
            }

            let json = String(data: outData, encoding: .utf8) ?? ""
            await MainActor.run {
                self.catalogRawJSON = json
                self.parseCatalogJSON()
            }
        }
    }

    private func loadKbReport(flowName: String) {
        kbReportError = nil
        kbReport = nil
        guard !projectPath.isEmpty else {
            kbReportError = "Укажите Project path в Settings."
            return
        }
        guard !venvActivatePath.isEmpty else {
            kbReportError = "Укажите путь к .venv/bin/activate в Settings."
            return
        }

        let cwd = URL(fileURLWithPath: projectPath, isDirectory: true)
        let shell = "cd \"\(escapePath(projectPath))\" && source \"\(escapePath(venvActivatePath))\" && python -m tg_magician kb-report-json --flow \"\(escape(flowName))\""

        Task.detached(priority: .userInitiated) { [shell, cwd] in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/zsh")
            p.arguments = ["-lc", shell]
            p.currentDirectoryURL = cwd

            let outPipe = Pipe()
            let errPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe

            do {
                try p.run()
            } catch {
                await MainActor.run { self.kbReportError = "Не удалось запустить kb-report-json: \(error)" }
                return
            }

            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()

            if p.terminationStatus != 0 {
                let es = String(data: errData, encoding: .utf8) ?? ""
                await MainActor.run { self.kbReportError = "kb-report-json exit=\(p.terminationStatus). \(es)" }
                return
            }

            let json = String(data: outData, encoding: .utf8) ?? ""
            struct Report: Decodable { let chunks: Int; let summaries: Int; let facts: Int; let qa: Int }
            guard let data = json.data(using: .utf8) else { return }
            do {
                let r = try JSONDecoder().decode(Report.self, from: data)
                await MainActor.run { self.kbReport = (chunks: r.chunks, summaries: r.summaries, facts: r.facts, qa: r.qa) }
            } catch {
                await MainActor.run { self.kbReportError = "Не удалось распарсить kb-report-json: \(error)" }
            }
        }
    }

    private func parseCatalogJSON() {
        struct Snapshot: Decodable {
            struct Folder: Decodable { let folder_id: Int; let title: String?; let dialog_ids: [Int]? }
            struct Dialog: Decodable { let dialog_id: Int; let title: String?; let username: String?; let dialog_type: String?; let message_count: Int?; let photo_id: Int? }
            struct Flow: Decodable {
                let flow_id: Int
                let name: String
                let dialog_ids: [Int]?
                let pipeline_key: String?
                let pipeline_title: String?
                let collection: String?
            }
            struct Pipeline: Decodable { let key: String; let title: String; let description: String? }
            let folders: [Folder]
            let dialogs: [Dialog]
            let flows: [Flow]
            let pipelines: [Pipeline]
            let default_pipeline_key: String?
        }
        guard let data = catalogRawJSON.data(using: .utf8) else { return }
        do {
            let s = try JSONDecoder().decode(Snapshot.self, from: data)
            folders = s.folders.map { (id: $0.folder_id, title: $0.title ?? "", dialogIds: $0.dialog_ids ?? []) }
            dialogs = s.dialogs.map {
                (
                    id: $0.dialog_id,
                    title: $0.title ?? "(no title)",
                    username: ($0.username ?? "").isEmpty ? nil : $0.username,
                    type: $0.dialog_type ?? "?",
                    messageCount: max(0, $0.message_count ?? 0),
                    photoId: $0.photo_id
                )
            }
            flows = s.flows.map {
                (
                    id: $0.flow_id,
                    name: $0.name,
                    dialogIds: $0.dialog_ids ?? [],
                    pipelineKey: $0.pipeline_key ?? "",
                    pipelineTitle: $0.pipeline_title,
                    collection: $0.collection
                )
            }
            pipelines = s.pipelines.map { (key: $0.key, title: $0.title, description: $0.description) }
            defaultPipelineKey = s.default_pipeline_key ?? ""
            // Восстановление выбранного потока: либо сохранённый, либо первый в списке.
            if let wantName = pendingSelectFlowNameAfterReload,
               let f = flows.first(where: { $0.name == wantName }) {
                selectedFlowIdStorage = f.id
                pendingSelectFlowNameAfterReload = nil
            } else if selectedFlowIdStorage != 0, flows.contains(where: { $0.id == selectedFlowIdStorage }) {
                // ok
            } else {
                selectedFlowIdStorage = 0
            }
        } catch {
            catalogError = "Не удалось распарсить catalog-json: \(error)"
        }
    }

    private func dialogLabel(_ d: (id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)) -> String {
        let u = (d.username?.isEmpty == false) ? " @\(d.username!)" : ""
        let base = "\(d.title)\(u)  [\(d.type)]"
        if d.messageCount > 0 {
            return "\(base)  msgs=\(d.messageCount)  id=\(d.id)"
        }
        return "\(base)  id=\(d.id)"
    }

    private func channelColumnWidths(totalWidth: CGFloat, outerPadding: CGFloat, columnGap: CGFloat) -> (left: CGFloat, right: CGFloat) {
        let availableWidth = max(0, totalWidth - outerPadding * 2 - columnGap)

        // Хотим 2/3 + 1/3, но обязательно учитываем минимальные ширины.
        let desiredLeft = availableWidth * 0.66
        let desiredRight = availableWidth * 0.34
        var leftW = max(420, desiredLeft)
        var rightW = max(320, desiredRight)

        // Если из-за minWidth вылезаем за доступную ширину — поджимаем.
        if leftW + rightW > availableWidth {
            // Сначала пробуем поджать левую колонку (если она выше минимума).
            let maxLeft = max(420, availableWidth - rightW)
            leftW = min(leftW, maxLeft)
        }
        if leftW + rightW > availableWidth {
            // Затем поджимаем правую (если всё ещё не влезает).
            let maxRight = max(320, availableWidth - leftW)
            rightW = min(rightW, maxRight)
        }
        return (leftW, rightW)
    }

    private var flowsSortedByName: [(id: Int, name: String, dialogIds: [Int], pipelineKey: String, pipelineTitle: String?, collection: String?)] {
        flows.sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
    }

    private var selectedFlow: (id: Int, name: String, dialogIds: [Int], pipelineKey: String, pipelineTitle: String?, collection: String?)? {
        guard selectedFlowIdStorage != 0 else { return nil }
        return flows.first(where: { $0.id == selectedFlowIdStorage })
    }

    private var selectedFlowName: String? {
        selectedFlow?.name
    }

    private func dialogsForFlow(_ f: (id: Int, name: String, dialogIds: [Int], pipelineKey: String, pipelineTitle: String?, collection: String?)) -> [(id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] {
        let m = dialogsById
        let ds = f.dialogIds.compactMap { m[$0] }
        return ds.sorted { $0.title.localizedCaseInsensitiveCompare($1.title) == .orderedAscending }
    }

    private func flowCard(flow f: (id: Int, name: String, dialogIds: [Int], pipelineKey: String, pipelineTitle: String?, collection: String?)) -> some View {
        let isSelected = (f.id == selectedFlowIdStorage)
        let resolved = dialogsForFlow(f)
        let preview = Array(resolved.prefix(8))
        let more = max(0, resolved.count - preview.count)

        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(f.name)
                        .font(.system(size: 15, weight: .semibold))
                    Text("Элементов: \(f.dialogIds.count)")
                        .font(.caption)
                        .foregroundColor(.secondary)
                }
                Spacer()
                HStack(spacing: 10) {
                    Button {
                        openFlowEditor(flowId: f.id)
                    } label: {
                        Image(systemName: "pencil")
                    }
                    .help("Редактировать")
                    .buttonStyle(.borderless)

                    Button(role: .destructive) {
                        deleteFlowId = f.id
                        isDeleteFlowConfirmPresented = true
                    } label: {
                        Image(systemName: "trash")
                    }
                    .help("Удалить")
                    .buttonStyle(.borderless)
                }
            }

            Divider()

            if preview.isEmpty {
                Text("— пусто —")
                    .foregroundColor(.secondary)
            } else {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(preview, id: \.id) { d in
                        dialogPreviewable(dialogId: d.id) {
                            HStack(spacing: 8) {
                                avatarView(dialogId: d.id, photoId: d.photoId, size: 18)
                                Text("\(d.title)  [\(d.type)]  id=\(d.id)")
                                    .font(.system(.caption, design: .monospaced))
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                            }
                        }
                    }
                    if more > 0 {
                        Button("… ещё \(more)") {
                            openFlowEditor(flowId: f.id)
                        }
                        .buttonStyle(.link)
                    }
                }
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 10)
                .fill(isSelected ? Color.accentColor.opacity(0.18) : Color(NSColor.controlBackgroundColor))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 10)
                .stroke(isSelected ? Color.accentColor.opacity(0.55) : Color(NSColor.separatorColor), lineWidth: 1)
        )
        .contentShape(RoundedRectangle(cornerRadius: 10))
        .onTapGesture {
            selectedFlowIdStorage = f.id
        }
        .onTapGesture(count: 2) {
            openFlowEditor(flowId: f.id)
        }
    }

    private func openFlowEditor(flowId: Int) {
        guard let f = flows.first(where: { $0.id == flowId }) else { return }
        flowEditorMode = .edit(flowId: f.id)
        flowEditorFlowId = f.id
        flowEditorDraftName = f.name
        flowEditorPipelineKey = f.pipelineKey
        flowEditorOriginalPipelineKey = f.pipelineKey
        flowEditorTab = .settings
        isFlowEditorPresented = true
        loadKbReport(flowName: f.name)
    }

    private var flowEditorSheet: some View {
        let isEdit = (flowEditorFlowId != 0)
        let currentFlow = flows.first(where: { $0.id == flowEditorFlowId })
        let listDialogs: [(id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)] =
            currentFlow.map { dialogsForFlow($0) } ?? []
        let collectionName: String? = {
            let name = flowEditorDraftName.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !name.isEmpty else { return nil }
            return collectionForFlowName(name)
        }()
        let collectionHint: String = {
            if !isEdit { return "Коллекция будет создана после сохранения." }
            return ""
        }()

        return VStack(spacing: 0) {
            HStack {
                Text(isEdit ? "Поток" : "Новый поток")
                    .font(.headline)
                Spacer()
                if isEdit {
                    Text("flow_id=\(flowEditorFlowId)")
                        .font(.caption)
                        .foregroundColor(.secondary)
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 16)
            .padding(.bottom, 8)

            Divider()

            HStack {
                Picker("", selection: $flowEditorTab) {
                    ForEach(FlowEditorTab.allCases) { tab in
                        Text(tab.rawValue).tag(tab)
                    }
                }
                .pickerStyle(.segmented)
                .frame(maxWidth: 360)
                Spacer()
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 10)

            Divider()

            ScrollView {
                if flowEditorTab == .settings {
                    VStack(alignment: .leading, spacing: 12) {
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text("Название")
                                    .frame(width: 80, alignment: .leading)
                                TextField("Например: Work / Family / Project X", text: $flowEditorDraftName)
                                    .textFieldStyle(.roundedBorder)
                            }
                        }

                        GroupBox {
                            VStack(alignment: .leading, spacing: 8) {
                                HStack(alignment: .top, spacing: 10) {
                                    Text("Pipeline")
                                        .frame(width: 80, alignment: .leading)
                                    Picker("", selection: $flowEditorPipelineKey) {
                                        Text("Не определено").tag("")
                                        ForEach(pipelines, id: \.key) { p in
                                            Text(p.title).tag(p.key)
                                        }
                                    }
                                    .pickerStyle(.menu)
                                    .frame(maxWidth: 280, alignment: .leading)
                                    .disabled(pipelines.isEmpty)
                                    Spacer()
                                }
                                if let desc = pipelines.first(where: { $0.key == flowEditorPipelineKey })?.description,
                                   !flowEditorPipelineKey.isEmpty {
                                    Text(desc)
                                        .font(.caption)
                                        .foregroundColor(.secondary)
                                }

                                HStack(spacing: 10) {
                                    Text("Коллекция")
                                        .frame(width: 80, alignment: .leading)
                                    Text(collectionName ?? "—")
                                        .font(.system(.caption, design: .monospaced))
                                        .foregroundColor(collectionName == nil ? .secondary : .primary)
                                        .lineLimit(1)
                                        .truncationMode(.middle)
                                    Spacer()
                                    Button("Collection Dashboard") {
                                        if let c = collectionName {
                                            openQdrantDashboard(collection: c)
                                        }
                                    }
                                    .disabled(collectionName == nil || qdrantDashboardURL(collection: collectionName ?? "") == nil)
                                }
                                if !collectionHint.isEmpty {
                                    Text(collectionHint)
                                        .font(.caption)
                                        .foregroundColor(.secondary)
                                }
                            }
                            .padding(8)
                        }

                        GroupBox {
                            VStack(alignment: .leading, spacing: 8) {
                                HStack {
                                    Text("Добавленные диалоги из Telegram")
                                        .font(.subheadline)
                                        .foregroundColor(.secondary)
                                    Spacer()
                                    Toggle("Компактно", isOn: $flowEditorCompactDialogs)
                                        .toggleStyle(.checkbox)
                                        .controlSize(.small)
                                    Text("Всего: \(listDialogs.count)")
                                        .font(.caption)
                                        .foregroundColor(.secondary)
                                }

                                if !isEdit {
                                    Text("Сначала создайте поток, затем добавляйте диалоги через правую панель (Folders Dialogs).")
                                        .foregroundColor(.secondary)
                                        .font(.caption)
                                        .padding(.vertical, 6)
                                }

                                if listDialogs.isEmpty {
                                    Text("— пусто —")
                                        .foregroundColor(.secondary)
                                        .font(.caption)
                                        .padding(.vertical, 6)
                                } else {
                                    VStack(alignment: .leading, spacing: 8) {
                                        ForEach(listDialogs, id: \.id) { d in
                                            HStack(spacing: 10) {
                                                if flowEditorCompactDialogs {
                                                    HStack(spacing: 8) {
                                                        avatarView(dialogId: d.id, photoId: d.photoId, size: 16)
                                                        VStack(alignment: .leading, spacing: 2) {
                                                            Text(d.title + ((d.username?.isEmpty == false) ? " @\(d.username!)" : ""))
                                                                .font(.caption)
                                                                .lineLimit(1)
                                                                .truncationMode(.tail)
                                                            Text("[\(d.type)]  msgs=\(d.messageCount)  id=\(d.id)")
                                                                .font(.system(.caption2, design: .monospaced))
                                                                .foregroundColor(.secondary)
                                                                .lineLimit(1)
                                                                .truncationMode(.tail)
                                                        }
                                                    }
                                                } else {
                                                    dialogRow(d)
                                                }
                                                Spacer()
                                                Button {
                                                    let fid = flowEditorFlowId
                                                    guard fid != 0 else { return }
                                                    runPython("python -m tg_magician flow-dialog-remove-id \(fid) \(d.id)")
                                                    pendingCatalogReloadAfterCommand = true
                                                    // Оптимистично обновим локальный state, чтобы UI не дёргался.
                                                    if let idx = flows.firstIndex(where: { $0.id == fid }) {
                                                        let cur = flows[idx]
                                                        flows[idx] = (
                                                            id: cur.id,
                                                            name: cur.name,
                                                            dialogIds: cur.dialogIds.filter { $0 != d.id },
                                                            pipelineKey: cur.pipelineKey,
                                                            pipelineTitle: cur.pipelineTitle,
                                                            collection: cur.collection
                                                        )
                                                    }
                                                } label: {
                                                    Image(systemName: "trash")
                                                }
                                                .help("Удалить из потока")
                                                .buttonStyle(.borderless)
                                                .controlSize(.small)
                                                .disabled(!isEdit)
                                                .opacity(hoveredFlowEditorDialogId == d.id ? 1.0 : 0.0)
                                            }
                                            .onHover { inside in
                                                hoveredFlowEditorDialogId = inside ? d.id : nil
                                            }
                                            if d.id != listDialogs.last?.id {
                                                Divider()
                                            }
                                        }
                                    }
                                }
                            }
                            .padding(8)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 12)
                } else {
                    VStack(alignment: .leading, spacing: 12) {
                        GroupBox("Действия") {
                            VStack(alignment: .leading, spacing: 8) {
                                HStack(spacing: 10) {
                                    Button("Построить базу знаний") {
                                        guard let name = currentFlow?.name else { return }
                                        pendingCatalogReloadAfterCommand = true
                                        pendingKbReportReloadAfterCommand = true
                                        pendingKbReportFlowNameAfterReload = name
                                        runPython("python -m tg_magician kb-build --flow \"\(escape(name))\"")
                                    }
                                    .disabled(flowEditorPipelineKey != "kb_split")
                                    Button("Сбросить курсор") {
                                        guard let name = currentFlow?.name else { return }
                                        resetKbCursorFlowName = name
                                        isResetKbCursorConfirmPresented = true
                                    }
                                    Button("Ingest flow") {
                                        guard let name = currentFlow?.name else { return }
                                        runPython("python -m tg_magician ingest-flow \"\(escape(name))\"")
                                    }
                                    Button("Сбросить ingest-курсор") {
                                        guard let name = currentFlow?.name else { return }
                                        resetIngestCursorFlowName = name
                                        isResetIngestCursorConfirmPresented = true
                                    }
                                    Button("Index flow") {
                                        guard let name = currentFlow?.name else { return }
                                        runPython("python -m tg_magician index --flow \"\(escape(name))\"")
                                    }
                                    Spacer()
                                }
                                .disabled(!isEdit || runner.isRunning)
                                if isIngestFlowRunning {
                                    HStack(spacing: 10) {
                                        Button(runner.isPaused ? "Возобновить" : "Пауза") {
                                            if runner.isPaused {
                                                runner.resume()
                                            } else {
                                                runner.pause()
                                            }
                                        }
                                        Button("Стоп") {
                                            runner.stop()
                                        }
                                        Text(runner.isPaused ? "Статус: пауза" : "Статус: работа")
                                            .font(.caption)
                                            .foregroundColor(.secondary)
                                        Spacer()
                                    }
                                }
                                if flowEditorPipelineKey != "kb_split" {
                                    Text("Для KB build выберите pipeline «Раздел базы знаний».")
                                        .font(.caption)
                                        .foregroundColor(.secondary)
                                }

                                HStack(spacing: 10) {
                                    Text("Прогресс:")
                                        .frame(width: 80, alignment: .leading)
                                    if runner.isRunning {
                                        Text(progressSummary ?? "Работаю…")
                                            .font(.caption)
                                            .foregroundColor(.secondary)
                                    } else if let code = runner.lastExitCode {
                                        Text("Завершено, exit=\(code)")
                                            .font(.caption)
                                            .foregroundColor(code == 0 ? .secondary : .red)
                                    } else {
                                        Text("—")
                                            .font(.caption)
                                            .foregroundColor(.secondary)
                                    }
                                    Spacer()
                                    Button("Открыть Output") {
                                        selectedTab = .output
                                    }
                                    .controlSize(.small)
                                    Button("Copy logs") {
                                        copyLastLinesToClipboard(lines: flowLogLinesCount)
                                    }
                                    .controlSize(.small)
                                    Button("Clear logs") {
                                        runner.clear()
                                    }
                                    .controlSize(.small)
                                }
                            }
                            .padding(8)
                        }

                        GroupBox("Логи") {
                            HStack {
                                Stepper("Строк: \(flowLogLinesCount)", value: $flowLogLinesCount, in: 10...300, step: 10)
                                Spacer()
                            }
                            .padding(.horizontal, 8)
                            .padding(.top, 8)
                            ScrollView {
                                Text(lastLines(text: runner.output, n: flowLogLinesCount))
                                    .font(.system(.caption, design: .monospaced))
                                    .foregroundColor(.secondary)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(8)
                            }
                            .frame(height: 160)
                            .padding(.horizontal, 8)
                            .padding(.bottom, 8)
                        }

                        GroupBox("Миниотчёт") {
                            VStack(alignment: .leading, spacing: 8) {
                                HStack {
                                    Button("Обновить отчёт") {
                                        guard let name = currentFlow?.name else { return }
                                        loadKbReport(flowName: name)
                                    }
                                    .disabled(!isEdit || runner.isRunning)
                                    Spacer()
                                }
                                if let err = kbReportError {
                                    Text(err).foregroundColor(.red)
                                } else if let r = kbReport {
                                    Text("chunks=\(r.chunks)  summaries=\(r.summaries)  facts=\(r.facts)  qa=\(r.qa)")
                                        .font(.system(.caption, design: .monospaced))
                                        .foregroundColor(.secondary)
                                } else {
                                    Text("Нет данных — нажмите «Обновить отчёт».")
                                        .font(.caption)
                                        .foregroundColor(.secondary)
                                }
                            }
                            .padding(8)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 12)
                }
            }

            Divider()

            HStack {
                Spacer()
                Button("Отмена") { isFlowEditorPresented = false }
                Button(isEdit ? "Сохранить" : "Создать") {
                    let name = flowEditorDraftName.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !name.isEmpty else { return }
                    let selectedPipeline = flowEditorPipelineKey.trimmingCharacters(in: .whitespacesAndNewlines)
                    if isEdit {
                        let fid = flowEditorFlowId
                        guard fid != 0 else { return }
                        var cmds: [String] = []
                        if name != currentFlow?.name {
                            cmds.append("python -m tg_magician flow-rename-id \(fid) \"\(escape(name))\"")
                        }
                        if selectedPipeline != flowEditorOriginalPipelineKey {
                            if selectedPipeline.isEmpty {
                                cmds.append("python -m tg_magician flow-clear-pipeline-id \(fid)")
                            } else {
                                cmds.append("python -m tg_magician flow-set-pipeline-id \(fid) \(selectedPipeline)")
                            }
                        }
                        if !cmds.isEmpty {
                            runPython(cmds.joined(separator: " && "))
                            pendingCatalogReloadAfterCommand = true
                        }
                        isFlowEditorPresented = false
                    } else {
                        var cmd = "python -m tg_magician flow-create \"\(escape(name))\""
                        if !selectedPipeline.isEmpty {
                            cmd += " --pipeline \(selectedPipeline)"
                        }
                        runPython(cmd)
                        pendingCatalogReloadAfterCommand = true
                        pendingSelectFlowNameAfterReload = name
                        isFlowEditorPresented = false
                    }
                }
                .keyboardShortcut(.defaultAction)
            }
            .padding(16)
        }
        .frame(width: 760, height: 640)
        .alert("Сбросить курсор?", isPresented: $isResetKbCursorConfirmPresented) {
            Button("Сбросить", role: .destructive) {
                guard let name = resetKbCursorFlowName else { return }
                runPython("python -m tg_magician kb-reset-cursor --flow \"\(escape(name))\"")
            }
            Button("Отмена", role: .cancel) {
                resetKbCursorFlowName = nil
            }
        } message: {
            Text("Курсор KB будет сброшен. При следующем запуске обработка пойдёт с начала.")
        }
        .alert("Сбросить ingest-курсор?", isPresented: $isResetIngestCursorConfirmPresented) {
            Button("Сбросить", role: .destructive) {
                guard let name = resetIngestCursorFlowName else { return }
                runPython("python -m tg_magician ingest-reset-cursor --flow \"\(escape(name))\"")
            }
            Button("Отмена", role: .cancel) {
                resetIngestCursorFlowName = nil
            }
        } message: {
            Text("Ingest-курсор будет сброшен. При следующем запуске ingest пойдёт с начала.")
        }
    }

    private func avatarView(dialogId: Int, photoId: Int?, size: CGFloat) -> some View {
        let img = avatarStore.image(
            dialogId: dialogId,
            photoId: photoId,
            projectPath: projectPath,
            venvActivatePath: venvActivatePath
        )
        return Group {
            if let img {
                Image(nsImage: img)
                    .resizable()
                    .scaledToFill()
            } else {
                Image(systemName: "person.crop.circle")
                    .resizable()
                    .scaledToFit()
                    .foregroundColor(.secondary)
            }
        }
        .frame(width: size, height: size)
        .clipShape(Circle())
    }

    private func dialogRow(_ d: (id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)) -> some View {
        dialogPreviewable(dialogId: d.id) {
            HStack(spacing: 8) {
                avatarView(dialogId: d.id, photoId: d.photoId, size: 20)
                VStack(alignment: .leading, spacing: 2) {
                    Text(d.title + ((d.username?.isEmpty == false) ? " @\(d.username!)" : ""))
                        .font(.body)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Text("[\(d.type)]  msgs=\(d.messageCount)  id=\(d.id)")
                        .font(.system(.caption2, design: .monospaced))
                        .foregroundColor(.secondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
            }
        }
    }

    private func dialogPreviewable<Content: View>(dialogId: Int, @ViewBuilder content: () -> Content) -> some View {
        return content()
            .contentShape(Rectangle())
            .contextMenu {
                Button("Превью (последние 20)") {
                    previewDialogId = dialogId
                    previewStore.open(dialogId: dialogId, projectPath: projectPath, venvActivatePath: venvActivatePath)
                    previewPopover.showAtMouseLocation(content: AnyView(dialogPreviewPopover(dialogId: dialogId)))
                }
                Button("Refresh (Telegram → SQLite)") {
                    previewDialogId = dialogId
                    previewStore.open(dialogId: dialogId, projectPath: projectPath, venvActivatePath: venvActivatePath, forceRefresh: true)
                    previewPopover.showAtMouseLocation(content: AnyView(dialogPreviewPopover(dialogId: dialogId)))
                }
            }
    }

    private func dialogPreviewPopover(dialogId: Int) -> some View {
        let dialogMeta = dialogsById[dialogId]
        let payload = previewStore.payload(dialogId: dialogId)
        let state = previewStore.state(dialogId: dialogId)
        let msgs = payload?.messages ?? []
        let refreshedAt = payload?.refreshed_at
        let err = state?.error
        let isLoading = state?.isLoading ?? false
        return VStack(alignment: .leading, spacing: 10) {
            HStack {
                HStack(spacing: 8) {
                    avatarView(dialogId: dialogId, photoId: dialogMeta?.photoId ?? nil, size: 22)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(dialogMeta?.title ?? "Диалог")
                            .font(.headline)
                        Text("id=\(dialogId)  \(dialogMeta?.type ?? "")")
                            .font(.caption2)
                            .foregroundColor(.secondary)
                    }
                }
                Spacer()
                Button {
                    previewStore.open(dialogId: dialogId, projectPath: projectPath, venvActivatePath: venvActivatePath, forceRefresh: true)
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .help("Обновить (последние 20 из Telegram → SQLite)")
                .buttonStyle(.borderless)
                Button {
                    previewDialogId = nil
                    previewPopover.close()
                } label: {
                    Image(systemName: "xmark.circle.fill")
                }
                .buttonStyle(.borderless)
            }
            Divider()
            if let refreshedAt, !refreshedAt.isEmpty {
                Text("Обновлено: \(formatPreviewTimestamp(refreshedAt))")
                    .font(.caption2)
                    .foregroundColor(.secondary)
            }
            if isLoading {
                HStack(spacing: 10) {
                    ProgressView()
                        .controlSize(.small)
                    Text("Загружаю…")
                        .foregroundColor(.secondary)
                        .font(.caption)
                }
            }
            if let err, !err.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Ошибка загрузки превью")
                        .font(.caption)
                        .foregroundColor(.secondary)
                    ScrollView {
                        Text(err)
                            .font(.system(.caption2, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(height: 110)
                }
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    if msgs.isEmpty {
                        Text("— нет данных —")
                            .foregroundColor(.secondary)
                    } else {
                        ForEach(Array(msgs.enumerated()), id: \.element.message_id) { idx, m in
                            let senderMeta = m.sender_id.flatMap { dialogsById[$0] }
                            VStack(alignment: .leading, spacing: 8) {
                                HStack(alignment: .top, spacing: 10) {
                                    avatarView(
                                        dialogId: m.sender_id ?? 0,
                                        photoId: senderMeta?.photoId ?? nil,
                                        size: 18
                                    )
                                    VStack(alignment: .leading, spacing: 3) {
                                        Text(messageHeader(m, senderMeta: senderMeta))
                                            .font(.caption)
                                            .foregroundColor(.secondary)
                                        Text(m.text.isEmpty ? "—" : m.text)
                                            .font(.system(.caption, design: .monospaced))
                                            .textSelection(.enabled)
                                    }
                                }
                                if idx != msgs.count - 1 {
                                    Divider()
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.vertical, 2)
            }
        }
        .padding(12)
        .frame(width: 520, height: 360)
    }

    private static let _isoFormatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    private static let _isoFormatterNoFrac: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    private static let _humanDateFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "ru_RU")
        f.dateStyle = .medium
        f.timeStyle = .short
        return f
    }()

    private func formatPreviewTimestamp(_ s: String) -> String {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty else { return s }
        let d = ContentView._isoFormatter.date(from: t) ?? ContentView._isoFormatterNoFrac.date(from: t)
        guard let d else { return s }
        return ContentView._humanDateFormatter.string(from: d)
    }

    private func collectionForFlowName(_ name: String) -> String {
        let base = name.trimmingCharacters(in: .whitespacesAndNewlines)
        return "[TG-MAGICIAN] \(base.isEmpty ? "flow" : base)"
    }

    private func qdrantDashboardURL(collection: String) -> URL? {
        guard let base = envValue("QDRANT_URL"), var url = URL(string: base) else { return nil }
        var s = url.absoluteString
        if s.hasSuffix("/") { s.removeLast() }
        let escaped = collection.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? collection
        s += "/dashboard#/collections/\(escaped)"
        return URL(string: s)
    }

    private func openQdrantDashboard(collection: String) {
        guard let url = qdrantDashboardURL(collection: collection) else { return }
        NSWorkspace.shared.open(url)
    }

    private func messageHeader(
        _ m: DialogPreviewMessage,
        senderMeta: (id: Int, title: String, username: String?, type: String, messageCount: Int, photoId: Int?)?
    ) -> String {
        let when = m.date.map { formatPreviewTimestamp($0) } ?? ""
        let who: String = {
            if let sm = senderMeta {
                if let u = sm.username, !u.isEmpty { return "\(sm.title) @\(u)" }
                return sm.title
            }
            if let sid = m.sender_id { return "id=\(sid)" }
            return "—"
        }()
        return [when.isEmpty ? nil : when, who.isEmpty ? nil : who, "msg=\(m.message_id)"]
            .compactMap { $0 }
            .joined(separator: " • ")
    }

    // MARK: - .env helpers + connection checks

    private func envValue(_ key: String) -> String? {
        let v = envLines.last(where: { $0.key == key })?.value
        let t = v?.trimmingCharacters(in: .whitespacesAndNewlines)
        return (t?.isEmpty == false) ? t : nil
    }

    private func connectionRow(title: String, baseUrl: String?, state: ConnState, onCheck: @escaping () -> Void) -> some View {
        HStack(alignment: .center, spacing: 10) {
            Text(title)
                .frame(width: 90, alignment: .leading)

            Text(baseUrl ?? "—")
                .font(.system(.caption, design: .monospaced))
                .foregroundColor(baseUrl == nil ? .secondary : .primary)
                .lineLimit(1)
                .truncationMode(.middle)
                .frame(maxWidth: .infinity, alignment: .leading)

            Button("Проверить соединение") { onCheck() }
                .disabled(baseUrl == nil || runner.isRunning)

            connSemaphore(state: state)
                .help(connHelp(state: state))
        }
    }

    private func connHelp(state: ConnState) -> String {
        switch state {
        case .idle:
            return "Ещё не проверяли"
        case .checking:
            return "Идёт проверка…"
        case .ok:
            return "Соединение успешно"
        case .fail(let e):
            return "Не удалось: \(e)"
        }
    }

    private func connSemaphore(state: ConnState) -> some View {
        switch state {
        case .idle:
            return AnyView(
                HStack(spacing: 6) {
                    Circle().fill(Color.secondary.opacity(0.35)).frame(width: 10, height: 10)
                    Text("—").foregroundColor(.secondary).font(.caption)
                }
                .frame(width: 110, alignment: .leading)
            )
        case .checking:
            return AnyView(
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Проверяю…").foregroundColor(.secondary).font(.caption)
                }
                .frame(width: 110, alignment: .leading)
            )
        case .ok:
            return AnyView(
                HStack(spacing: 6) {
                    Circle().fill(Color.green).frame(width: 10, height: 10)
                    Text("Удачно").foregroundColor(.green).font(.caption)
                }
                .frame(width: 110, alignment: .leading)
            )
        case .fail:
            return AnyView(
                HStack(spacing: 6) {
                    Circle().fill(Color.red).frame(width: 10, height: 10)
                    Text("Неудачно").foregroundColor(.red).font(.caption)
                }
                .frame(width: 110, alignment: .leading)
            )
        }
    }

    private func checkLLM() {
        llmConn = .checking
        Task {
            let base = envValue("VLLM_BASE_URL")
            let apiKey = envValue("VLLM_API_KEY")
            let headers: [String: String] = {
                guard let apiKey, !apiKey.isEmpty else { return [:] }
                return ["Authorization": "Bearer \(apiKey)"]
            }()
            let result = await checkHTTP(baseUrl: base, candidates: ["models", "v1/models"], headers: headers)
            llmConn = result.ok ? .ok : .fail(result.error ?? "unreachable")
        }
    }

    private func checkQdrant() {
        qdrantConn = .checking
        Task {
            let base = envValue("QDRANT_URL")
            let apiKey = envValue("QDRANT_API_KEY")
            let headers: [String: String] = {
                guard let apiKey, !apiKey.isEmpty else { return [:] }
                return ["api-key": apiKey]
            }()
            let result = await checkHTTP(baseUrl: base, candidates: ["readyz", "collections"], headers: headers)
            qdrantConn = result.ok ? .ok : .fail(result.error ?? "unreachable")
        }
    }

    private func checkEmbeddings() {
        embeddingsConn = .checking
        Task {
            let base = envValue("EMBEDDINGS_BASE_URL")
            let apiKey = envValue("EMBEDDINGS_API_KEY")
            let headerName = envValue("EMBEDDINGS_API_KEY_HEADER") ?? "Authorization"
            let headers: [String: String] = {
                guard let apiKey, !apiKey.isEmpty else { return [:] }
                if headerName.lowercased() == "authorization" {
                    return ["Authorization": "Bearer \(apiKey)"]
                }
                return [headerName: apiKey]
            }()
            let result = await checkHTTP(baseUrl: base, candidates: ["health", "v1/models", ""], headers: headers)
            embeddingsConn = result.ok ? .ok : .fail(result.error ?? "unreachable")
        }
    }

    private func checkHTTP(
        baseUrl: String?,
        candidates: [String],
        headers: [String: String]
    ) async -> (ok: Bool, error: String?) {
        guard let baseUrl, let base = URL(string: baseUrl) else {
            return (false, "URL не задан или некорректный")
        }
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 5
        cfg.timeoutIntervalForResource = 8
        let session = URLSession(configuration: cfg)

        var lastErr: String? = nil
        for path in candidates {
            let url: URL = {
                if path.isEmpty { return base }
                var s = base.absoluteString
                if !s.hasSuffix("/") { s += "/" }
                s += path.hasPrefix("/") ? String(path.dropFirst()) : path
                return URL(string: s) ?? base
            }()
            var req = URLRequest(url: url)
            req.httpMethod = "GET"
            for (k, v) in headers {
                req.setValue(v, forHTTPHeaderField: k)
            }
            do {
                let (_, resp) = try await session.data(for: req)
                if let h = resp as? HTTPURLResponse {
                    if (200..<400).contains(h.statusCode) {
                        return (true, nil)
                    }
                    lastErr = "HTTP \(h.statusCode)"
                } else {
                    lastErr = "Не HTTP-ответ"
                }
            } catch {
                lastErr = error.localizedDescription
            }
        }
        return (false, lastErr ?? "unreachable")
    }

    private func saveEnv() {
        guard envLoaded else { return }
        do {
            let url = URL(fileURLWithPath: envPath)
            var f = EnvFile(lines: envLines)
            // Нормализуем raw для KV строк
            for i in f.lines.indices {
                if let k = f.lines[i].key {
                    f.lines[i].raw = "\(k)=\(f.lines[i].value ?? "")"
                }
            }
            try f.save(to: url)
            envLines = f.lines
            envLoadError = nil
        } catch {
            envLoadError = "Не удалось сохранить .env: \(error)"
        }
    }

    private func pickProjectFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "Choose"
        panel.begin { resp in
            guard resp == .OK, let url = panel.url else { return }
            projectPath = url.path
            // Подставим типовые пути, если пусто
            if envPath.isEmpty {
                envPath = url.appendingPathComponent(".env").path
            }
            if venvActivatePath.isEmpty {
                venvActivatePath = url.appendingPathComponent(".venv/bin/activate").path
            }
            loadEnv()
        }
    }

    private func pickEnvFile() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.prompt = "Choose"
        panel.begin { resp in
            guard resp == .OK, let url = panel.url else { return }
            envPath = url.path
            loadEnv()
        }
    }

    private func pickActivateFile() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.prompt = "Choose"
        panel.begin { resp in
            guard resp == .OK, let url = panel.url else { return }
            venvActivatePath = url.path
        }
    }

    private func escape(_ s: String) -> String {
        s.replacingOccurrences(of: "\"", with: "\\\"")
    }

    private func escapePath(_ s: String) -> String {
        s.replacingOccurrences(of: "\"", with: "\\\"")
    }

    private func copyAllOutputToClipboard() {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(runner.output, forType: .string)
    }

    private func copyLastLinesToClipboard(lines: Int) {
        let pb = NSPasteboard.general
        pb.clearContents()
        let text = lastLines(text: runner.output, n: lines)
        pb.setString(text, forType: .string)
    }

    private func copyErrorContextToClipboard(contextLines: Int = 30) {
        let text = runner.output
        let ctx = extractErrorContext(text: text, contextLines: contextLines) ?? lastLines(text: text, n: contextLines)
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(ctx, forType: .string)
    }

    private func extractErrorContext(text: String, contextLines: Int) -> String? {
        // Пытаемся найти последний traceback и добавить к нему N строк контекста перед ним.
        let lines = text.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        guard !lines.isEmpty else { return nil }

        func isTracebackLine(_ s: String) -> Bool {
            if s.contains("Traceback (most recent call last)") { return true }
            // Rich traceback иногда печатает коробки с "Traceback" внутри
            if s.contains("Traceback") && (s.contains("╭") || s.contains("╰") || s.contains("│")) { return true }
            return false
        }

        guard let startIdx = lines.lastIndex(where: isTracebackLine) else { return nil }
        let from = max(0, startIdx - contextLines)
        return lines[from..<lines.count].joined(separator: "\n")
    }

    private func lastLines(text: String, n: Int) -> String {
        let lines = text.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        guard !lines.isEmpty else { return "" }
        let from = max(0, lines.count - n)
        return lines[from..<lines.count].joined(separator: "\n")
    }
}

