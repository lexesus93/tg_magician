import Foundation
import AppKit

@MainActor
final class AvatarStore: ObservableObject {
    private let cache = NSCache<NSString, NSImage>()
    private var inFlight: Set<String> = []
    private var latestKeyByDialog: [Int: String] = [:]

    func image(
        dialogId: Int,
        photoId: Int?,
        projectPath: String,
        venvActivatePath: String
    ) -> NSImage? {
        guard dialogId != 0, let photoId else { return nil }
        guard !projectPath.isEmpty, !venvActivatePath.isEmpty else { return nil }

        let key = "\(dialogId):\(photoId)"
        if let img = cache.object(forKey: key as NSString) {
            return img
        }

        // Если у диалога сменился ключ — выкинем прошлый из памяти, чтобы не раздуваться.
        if let prev = latestKeyByDialog[dialogId], prev != key {
            cache.removeObject(forKey: prev as NSString)
        }
        latestKeyByDialog[dialogId] = key

        if inFlight.contains(key) {
            return nil
        }
        inFlight.insert(key)

        Task.detached(priority: .utility) { [key, dialogId, photoId, projectPath, venvActivatePath] in
            defer {
                Task { @MainActor in
                    self.inFlight.remove(key)
                }
            }

            let shell = """
            cd "\(projectPath.replacingOccurrences(of: "\"", with: "\\\""))" && \
            source "\(venvActivatePath.replacingOccurrences(of: "\"", with: "\\\""))" && \
            python -m tg_magician avatar-fetch \(dialogId)
            """

            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/zsh")
            p.arguments = ["-lc", shell]
            p.currentDirectoryURL = URL(fileURLWithPath: projectPath, isDirectory: true)

            let outPipe = Pipe()
            let errPipe = Pipe()
            p.standardOutput = outPipe
            p.standardError = errPipe

            do {
                try p.run()
            } catch {
                return
            }

            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            _ = errPipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()

            if p.terminationStatus != 0 {
                return
            }

            let raw = String(data: outData, encoding: .utf8) ?? ""
            let line = raw.split(whereSeparator: \.isNewline).first.map(String.init) ?? ""
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty {
                return
            }

            let url: URL
            if trimmed.hasPrefix("/") {
                url = URL(fileURLWithPath: trimmed)
            } else {
                url = URL(fileURLWithPath: projectPath).appendingPathComponent(trimmed)
            }

            guard let img = NSImage(contentsOf: url) else {
                return
            }

            await MainActor.run {
                // Защитимся от гонки: если за время загрузки photoId сменился, не кладём в кэш.
                if "\(dialogId):\(photoId)" != (self.latestKeyByDialog[dialogId] ?? "") {
                    return
                }
                self.cache.setObject(img, forKey: key as NSString)
                self.objectWillChange.send()
            }
        }

        return nil
    }
}

