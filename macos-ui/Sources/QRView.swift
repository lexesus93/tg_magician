import SwiftUI
import CoreImage.CIFilterBuiltins

struct QRView: View {
    let text: String
    let size: CGFloat

    private let context = CIContext()
    private let filter = CIFilter.qrCodeGenerator()

    var body: some View {
        if let img = makeImage() {
            Image(nsImage: img)
                .interpolation(.none)
                .resizable()
                .frame(width: size, height: size)
                .background(Color.white)
                .cornerRadius(8)
        } else {
            Text("Не удалось построить QR")
        }
    }

    private func makeImage() -> NSImage? {
        filter.setValue(Data(text.utf8), forKey: "inputMessage")
        filter.correctionLevel = "M"
        guard let output = filter.outputImage else { return nil }
        // Увеличим масштаб, чтобы QR был читаемым
        let scaled = output.transformed(by: CGAffineTransform(scaleX: 10, y: 10))
        guard let cg = context.createCGImage(scaled, from: scaled.extent) else { return nil }
        let ns = NSImage(cgImage: cg, size: NSSize(width: scaled.extent.width, height: scaled.extent.height))
        return ns
    }
}

