import SwiftUI
import AppKit

@MainActor
final class PreviewPopoverManager: ObservableObject {
    private var popover: NSPopover?

    func show(from view: NSView, rect: NSRect, preferredEdge: NSRectEdge = .maxX, content: AnyView) {
        let p: NSPopover
        if let existing = popover {
            p = existing
        } else {
            let np = NSPopover()
            np.behavior = .transient // закрывается по клику вне, но не мешает скроллить внутри
            np.animates = true
            popover = np
            p = np
        }

        if let hc = p.contentViewController as? NSHostingController<AnyView> {
            hc.rootView = content
        } else {
            p.contentViewController = NSHostingController(rootView: content)
        }

        // Если уже открыт — перезапустим, чтобы якорь пересчитался корректно.
        if p.isShown {
            p.performClose(nil)
        }
        p.show(relativeTo: rect, of: view, preferredEdge: preferredEdge)
    }

    /// Показывает поповер возле текущей позиции мыши (якорим к contentView окна).
    /// Это устойчивее, чем якориться к строкам внутри SwiftUI `List`/`NSTableView`.
    func showAtMouseLocation(content: AnyView) {
        guard let window = NSApp.keyWindow ?? NSApp.mainWindow,
              let view = window.contentView else {
            return
        }
        let screenPoint = NSEvent.mouseLocation
        let windowPoint = window.convertPoint(fromScreen: screenPoint)
        let viewPoint = view.convert(windowPoint, from: nil)
        let rect = NSRect(x: viewPoint.x, y: viewPoint.y, width: 1, height: 1)
        show(from: view, rect: rect, preferredEdge: .maxY, content: content)
    }

    func close() {
        popover?.performClose(nil)
    }
}

