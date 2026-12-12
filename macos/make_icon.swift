// This script draws the app icon of MemConstruct.app. Run: swift macos/make_icon.swift <out.iconset>
// macos/install.sh then runs iconutil -c icns on the folder. The icon is a macOS-style rounded square in
// the dark colors of the web UI. It has a violet glow, a white brain, and one dot for each kind of work.
import AppKit

func color(_ hex: Int, _ alpha: CGFloat = 1) -> NSColor {
    NSColor(red: CGFloat(hex >> 16 & 0xff) / 255, green: CGFloat(hex >> 8 & 0xff) / 255, blue: CGFloat(hex & 0xff) / 255, alpha: alpha)
}

func draw(_ size: CGFloat) -> NSBitmapImageRep {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size), pixelsHigh: Int(size), bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let s = size / 1024  // The drawing uses a 1024 grid. macOS icons keep a margin around the shape.
    let tile = NSRect(x: 100 * s, y: 100 * s, width: 824 * s, height: 824 * s)
    let shape = NSBezierPath(roundedRect: tile, xRadius: 185 * s, yRadius: 185 * s)

    // Draw a soft drop shadow under the tile.
    NSGraphicsContext.saveGraphicsState()
    let shadow = NSShadow()
    shadow.shadowColor = NSColor.black.withAlphaComponent(0.4)
    shadow.shadowBlurRadius = 24 * s
    shadow.shadowOffset = NSSize(width: 0, height: -10 * s)
    shadow.set()
    color(0x16171d).setFill()
    shape.fill()
    NSGraphicsContext.restoreGraphicsState()

    // Fill the tile with the page background. Add a violet glow behind the brain and a faint top highlight.
    NSGraphicsContext.saveGraphicsState()
    shape.addClip()
    NSGradient(starting: color(0x23242c), ending: color(0x0f1014))!.draw(in: shape, angle: -90)
    NSGradient(starting: color(0x7c6cf0, 0.55), ending: color(0x7c6cf0, 0))!
        .draw(fromCenter: NSPoint(x: tile.midX, y: tile.midY + 30 * s), radius: 0,
              toCenter: NSPoint(x: tile.midX, y: tile.midY + 30 * s), radius: 380 * s, options: [])
    NSGradient(starting: NSColor.white.withAlphaComponent(0.10), ending: NSColor.white.withAlphaComponent(0))!
        .draw(in: NSRect(x: tile.minX, y: tile.midY, width: tile.width, height: tile.height / 2), angle: -90)
    NSGraphicsContext.restoreGraphicsState()

    // Draw a thin violet rim.
    color(0x7c6cf0, 0.35).setStroke()
    let rim = NSBezierPath(roundedRect: tile.insetBy(dx: 3 * s, dy: 3 * s), xRadius: 182 * s, yRadius: 182 * s)
    rim.lineWidth = 6 * s
    rim.stroke()

    // Draw the brain in white.
    let config = NSImage.SymbolConfiguration(pointSize: 400 * s, weight: .regular)
        .applying(NSImage.SymbolConfiguration(paletteColors: [.white]))
    if let brain = NSImage(systemSymbolName: "brain", accessibilityDescription: nil)?.withSymbolConfiguration(config) {
        let b = brain.size
        brain.draw(in: NSRect(x: tile.midX - b.width / 2, y: tile.midY - b.height / 2 + 40 * s, width: b.width, height: b.height))
    }

    // Draw three dots under the brain in the badge colors of to review, task verdicts, and aliases.
    let dot: CGFloat = 70 * s, gap: CGFloat = 34 * s
    var x = tile.midX - (3 * dot + 2 * gap) / 2
    for hex in [0xf5b041, 0xe07ad8, 0x86b6f6] {
        color(hex).setFill()
        NSBezierPath(ovalIn: NSRect(x: x, y: tile.minY + 120 * s, width: dot, height: dot)).fill()
        x += dot + gap
    }

    NSGraphicsContext.restoreGraphicsState()
    return rep
}

guard CommandLine.arguments.count == 2 else {
    FileHandle.standardError.write(Data("Usage: swift macos/make_icon.swift <out.iconset>\n".utf8))
    exit(2)
}
let folder = CommandLine.arguments[1]
try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
for (name, size) in [("16x16", 16), ("16x16@2x", 32), ("32x32", 32), ("32x32@2x", 64), ("128x128", 128), ("128x128@2x", 256),
                     ("256x256", 256), ("256x256@2x", 512), ("512x512", 512), ("512x512@2x", 1024)] {
    let png = draw(CGFloat(size)).representation(using: .png, properties: [:])!
    try png.write(to: URL(fileURLWithPath: "\(folder)/icon_\(name).png"))
}
