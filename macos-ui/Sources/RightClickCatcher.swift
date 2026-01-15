import SwiftUI
import AppKit

enum RightClickPreviewAction: String {
    case preview
    case refresh
}

struct RightClickCatcher: NSViewRepresentable {
    var onAction: (RightClickPreviewAction, NSView, NSRect) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(onAction: onAction) }

    func makeNSView(context: Context) -> NSView {
        let v = RightClickableView()
        v.onRightMouseDown = { view, event, rect in
            context.coordinator.presentMenu(view: view, event: event, rect: rect)
        }
        return v
    }

    func updateNSView(_ nsView: NSView, context: Context) {
        context.coordinator.onAction = onAction
        (nsView as? RightClickableView)?.onRightMouseDown = { view, event, rect in
            context.coordinator.presentMenu(view: view, event: event, rect: rect)
        }
    }

    final class RightClickableView: NSView {
        var onRightMouseDown: ((NSView, NSEvent, NSRect) -> Void)?

        override func rightMouseDown(with event: NSEvent) {
            let p = convert(event.locationInWindow, from: nil)
            let rect = NSRect(x: p.x, y: p.y, width: 1, height: 1)
            onRightMouseDown?(self, event, rect)
        }
    }

    final class Coordinator: NSObject {
        weak var lastView: NSView?
        var lastRect: NSRect = .zero
        var onAction: (RightClickPreviewAction, NSView, NSRect) -> Void

        init(onAction: @escaping (RightClickPreviewAction, NSView, NSRect) -> Void) {
            self.onAction = onAction
        }

        func presentMenu(view: NSView, event: NSEvent, rect: NSRect) {
            lastView = view
            lastRect = rect

            let menu = NSMenu()
            let a = NSMenuItem(title: "Превью (последние 20)", action: #selector(menuItemSelected(_:)), keyEquivalent: "")
            a.representedObject = RightClickPreviewAction.preview.rawValue
            a.target = self
            menu.addItem(a)

            let b = NSMenuItem(title: "Обновить превью", action: #selector(menuItemSelected(_:)), keyEquivalent: "")
            b.representedObject = RightClickPreviewAction.refresh.rawValue
            b.target = self
            menu.addItem(b)

            NSMenu.popUpContextMenu(menu, with: event, for: view)
        }

        @objc func menuItemSelected(_ item: NSMenuItem) {
            guard let v = lastView else { return }
            guard let raw = item.representedObject as? String, let action = RightClickPreviewAction(rawValue: raw) else { return }
            onAction(action, v, lastRect)
        }
    }
}

