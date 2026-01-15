import SwiftUI
import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    private func showAllWindows() {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
        for w in NSApp.windows {
            w.makeKeyAndOrderFront(nil)
        }
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        // Важно выставить policy как можно раньше, иначе приложение может стартовать как "accessory"
        // и его будет сложно активировать/показать в Dock.
        NSApp.setActivationPolicy(.regular)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Гарантируем, что приложение становится активным и окно выходит на передний план.
        showAllWindows()
        // Иногда окно ещё не создано на первом тике — повторим через небольшой delay.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { [weak self] in
            self?.showAllWindows()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
            self?.showAllWindows()
        }
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        // Если пользователь кликнул по Dock/трею и окно не поднялось — поднимем.
        showAllWindows()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        // Если окно было свернуто/спрятано, повторная активация приложения (клик по Dock)
        // должна поднимать окно обратно.
        showAllWindows()
        return true
    }
}

@main
struct TgMagicianUIApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate

    var body: some Scene {
        WindowGroup {
            ContentView()
        }
        .windowStyle(.automatic)
    }
}

