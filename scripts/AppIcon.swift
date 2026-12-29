// Render the two local app icons from the same geometry at each macOS scale.
import CoreGraphics
import Foundation
import ImageIO

let engine = CommandLine.arguments[1]
let destination = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
let rgb = CGColorSpace(name: CGColorSpace.sRGB)!

func color(_ n: Int, _ opacity: CGFloat = 1) -> CGColor {
    CGColor(colorSpace: rgb, components: [CGFloat(n >> 16) / 255,
        CGFloat(n >> 8 & 255) / 255, CGFloat(n & 255) / 255, opacity])!
}

func icon(_ pixels: Int) -> CGImage {
    let c = CGContext(data: nil, width: pixels, height: pixels, bitsPerComponent: 8,
                      bytesPerRow: 0, space: rgb, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    let scale = CGFloat(pixels) / 1024
    c.scaleBy(x: scale, y: scale)
    let rust = engine == "rust"
    let background = rust ? [0xffb14a, 0xd8541b, 0x7b250d] : [0x58e2d1, 0x007d88, 0x063556]
    let top = rust ? 0xffdfb5 : 0xc1f8f6
    let rim = rust ? 0xffb484 : 0x42d2db
    let ink = rust ? 0x62291f : 0x063248
    func shade(_ path: CGPath, _ colors: [Int], angle: CGFloat = 0) {
        let gradient = CGGradient(colorsSpace: rgb, colors: colors.map { color($0) } as CFArray, locations: nil)!
        let b = path.boundingBoxOfPath
        c.saveGState()
        c.addPath(path)
        c.clip()
        c.drawLinearGradient(gradient, start: CGPoint(x: b.midX - b.width * angle, y: b.maxY),
                             end: CGPoint(x: b.midX + b.width * angle, y: b.minY),
                             options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
        c.restoreGState()
    }
    func shadow(_ path: CGPath, size: CGFloat, opacity: CGFloat) {
        c.saveGState()
        c.setShadow(offset: CGSize(width: 0, height: -size * scale * 0.55), blur: size * scale,
                    color: color(0, opacity))
        c.addPath(path)
        c.setFillColor(color(ink))
        c.fillPath()
        c.restoreGState()
    }
    func edge(_ path: CGPath, _ opacity: CGFloat) {
        c.addPath(path)
        c.setLineWidth(4)
        c.setStrokeColor(color(0xffffff, opacity))
        c.strokePath()
    }
    let backdrop = CGPath(roundedRect: CGRect(x: 100, y: 100, width: 824, height: 824),
                          cornerWidth: 184, cornerHeight: 184, transform: nil)
    shadow(backdrop, size: 32, opacity: 0.31)
    shade(backdrop, background, angle: 0.19)
    edge(backdrop, 0.3)

    func plate(_ y: CGFloat) -> CGPath {
        let path = CGMutablePath()
        path.move(to: CGPoint(x: 470, y: y + 119))
        path.addQuadCurve(to: CGPoint(x: 554, y: y + 119), control: CGPoint(x: 512, y: y + 137))
        path.addLine(to: CGPoint(x: 786, y: y + 23))
        path.addQuadCurve(to: CGPoint(x: 786, y: y - 23), control: CGPoint(x: 839, y: y))
        path.addLine(to: CGPoint(x: 554, y: y - 119))
        path.addQuadCurve(to: CGPoint(x: 470, y: y - 119), control: CGPoint(x: 512, y: y - 137))
        path.addLine(to: CGPoint(x: 238, y: y - 23))
        path.addQuadCurve(to: CGPoint(x: 238, y: y + 23), control: CGPoint(x: 185, y: y))
        path.closeSubpath()
        return path
    }
    for level in 0...2 {
        let y: CGFloat = 403 + CGFloat(level * 136)
        let underside = plate(y - 60)
        shadow(underside, size: 38, opacity: 0.48)
        let body = CGMutablePath()
        body.addPath(underside)
        body.addRect(CGRect(x: 211.5, y: y - 60, width: 601, height: 61))
        shade(body, [ink, ink, 0x101929])
        let surface = plate(y)
        shade(surface, level == 2 ? [0xffffff, top] : [top, rim], angle: 0.18)
        edge(surface, 0.72)
        if pixels >= 32 {
            c.setFillColor(color(top))
            c.fillEllipse(in: CGRect(x: 707, y: y - 92, width: 21, height: 21))
        }
    }
    return c.makeImage()!
}

for points in [16, 32, 128, 256, 512] {
    for density in 1...2 {
        let size = points * density
        let name = "icon_\(points)x\(points)" + (density == 2 ? "@2x" : "") + ".png"
        let output = destination.appendingPathComponent(name) as CFURL
        let target = CGImageDestinationCreateWithURL(output, "public.png" as CFString, 1, nil)!
        CGImageDestinationAddImage(target, icon(size), nil)
        precondition(CGImageDestinationFinalize(target), "Failed to render \(name)")
    }
}
