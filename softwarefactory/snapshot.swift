import AppKit
import XCTest

@MainActor
private func sfactorySnapshot(_ window: NSWindow?, _ path: String) {
    sfactorySnapshot(window?.contentView, path)
}

@MainActor
private func sfactorySnapshot(_ view: NSView?, _ path: String) {
    guard let view, !view.bounds.isEmpty else {
        XCTFail("Vue de capture absente")
        return
    }
    view.layoutSubtreeIfNeeded()
    view.displayIfNeeded()
    guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
        XCTFail("Capture AppKit indisponible")
        return
    }
    view.cacheDisplay(in: view.bounds, to: bitmap)
    do {
        let source = try XCTUnwrap(bitmap.cgImage)
        let canvas = try XCTUnwrap(CGContext(
            data: nil, width: source.width, height: source.height, bitsPerComponent: 8, bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
        ))
        let bounds = CGRect(x: 0, y: 0, width: source.width, height: source.height)
        view.effectiveAppearance.performAsCurrentDrawingAppearance {
            canvas.setFillColor((view.window?.backgroundColor ?? NSColor.windowBackgroundColor).cgColor)
            canvas.fill(bounds)
        }
        canvas.draw(source, in: bounds)
        let rendered = NSBitmapImageRep(cgImage: try XCTUnwrap(canvas.makeImage()))
        let data = try XCTUnwrap(rendered.representation(using: .png, properties: [:]))
        try data.write(to: URL(fileURLWithPath: path))
    } catch {
        XCTFail("Capture AppKit : \(error)")
    }
}
