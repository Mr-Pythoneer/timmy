import CoreGraphics
import Foundation
import ImageIO
import Vision

/// ocr {path, region?: [x,y,w,h] in pixels, languages?: ["en-US", …], min_conf?}
///   → {lines: [{text, box:[x,y,w,h], conf}], w, h}
/// Boxes are pixel coordinates of the full image, top-left origin, in reading order.
/// Needs no permission (it only reads a file).
enum OCRService {
    static func recognize(_ p: Params) throws -> JSONObject {
        let path = Paths.expand(try p.requireString("path"))
        guard FileManager.default.fileExists(atPath: path) else {
            throw BridgeError.notFound("no such file: \(path)")
        }
        guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
              let full = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
            throw BridgeError.badRequest("not a readable image: \(path)")
        }

        var image = full
        var offset = CGPoint.zero
        if p.has("region") {
            guard let r = p.doubles("region"), r.count == 4 else {
                throw BridgeError.badRequest("region must be [x, y, w, h] in pixels")
            }
            let bounds = CGRect(x: 0, y: 0, width: full.width, height: full.height)
            let rect = CGRect(x: r[0], y: r[1], width: r[2], height: r[3]).integral.intersection(bounds)
            guard !rect.isNull, rect.width >= 4, rect.height >= 4, let cropped = full.cropping(to: rect) else {
                throw BridgeError.badRequest("region \(r) is outside the \(full.width)x\(full.height) image")
            }
            image = cropped
            offset = rect.origin
        }

        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = true
        if let langs = p.strings("languages"), !langs.isEmpty {
            request.recognitionLanguages = langs
        }
        let minConf = Float(p.double("min_conf") ?? 0)

        let handler = VNImageRequestHandler(cgImage: image, options: [:])
        do {
            try handler.perform([request])
        } catch {
            throw BridgeError.internalError("Vision failed: \(error.localizedDescription)")
        }

        let w = Double(image.width)
        let h = Double(image.height)
        struct Line { let text: String; let box: CGRect; let conf: Float }
        var lines: [Line] = []
        for obs in request.results ?? [] {
            guard let top = obs.topCandidates(1).first, top.confidence >= minConf else { continue }
            let bb = obs.boundingBox  // normalized, bottom-left origin
            let box = CGRect(x: bb.minX * w + offset.x, y: (1 - bb.maxY) * h + offset.y,
                             width: bb.width * w, height: bb.height * h)
            lines.append(Line(text: top.string, box: box, conf: top.confidence))
        }
        // Reading order: rows top to bottom (same row if vertical centres are close), then left to right.
        lines.sort { $0.box.midY < $1.box.midY }
        var rows: [[Line]] = []
        for l in lines {
            if let first = rows.last?.first, abs(l.box.midY - first.box.midY) <= min(l.box.height, first.box.height) / 2 {
                rows[rows.count - 1].append(l)
            } else {
                rows.append([l])
            }
        }
        let ordered = rows.flatMap { $0.sorted { $0.box.minX < $1.box.minX } }
        return [
            "lines": ordered.map { l -> JSONObject in
                [
                    "text": l.text,
                    "box": [l.box.minX, l.box.minY, l.box.width, l.box.height].map { Int($0.rounded()) },
                    "conf": (Double(l.conf) * 1000).rounded() / 1000,
                ]
            },
            "w": full.width,
            "h": full.height,
        ]
    }
}
