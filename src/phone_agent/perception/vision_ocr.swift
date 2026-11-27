// Read a local screenshot and emit Vision text boxes as top-left pixel coordinates.
// Apple API: https://developer.apple.com/documentation/vision/recognizing-text-in-images
// SDK VNRecognizeTextRequest.h: revision 2 (macOS 11+) adds Chinese in accurate mode;
// supportedRecognitionLanguages() is available on macOS 12+. Revision 3 needs macOS 13.
import CoreGraphics
import Darwin
import Dispatch
import Foundation
import ImageIO
import Vision

struct TextLine: Encodable {
    let text: String
    let confidence: Float
    let bounds: [Double]
}

struct OCRResult: Encodable {
    let image_width: Int
    let image_height: Int
    let coordinate_space = "image_px_top_left"
    let request_revision: Int
    let recognition_languages: [String]
    let observations: [TextLine]
}

struct OCRFailure: Error, Encodable {
    let error: String
    let message: String
}

// The optional fourth CLI argument deliberately exposes only CPU scheduling.
// SDK VNRecognizeTextRequest.h: revision 2 fast mode does not support Chinese.
struct OCRProfile: Decodable {
    let cpu_only: Bool
}

struct RequestProfile: Encodable {
    let cpu_only: Bool
    let recognition_level = "accurate"
    let request_revision: Int
    let recognition_languages: [String]
    let uses_language_correction: Bool
    let minimum_text_height: Float
}

struct OCRMetrics: Encodable {
    let schema_version = 1
    var image_decode_ms = 0.0
    var request_setup_ms = 0.0
    var language_support_ms = 0.0
    var vision_perform_ms = 0.0
    var candidate_hints_ms = 0.0
    var serialization_ms = 0.0
    var wall_ms = 0.0
    var cpu_user_ms: Double?
    var cpu_system_ms: Double?
    var profile: RequestProfile?
}

func elapsedMS(_ start: UInt64) -> Double {
    return Double(DispatchTime.now().uptimeNanoseconds - start) / 1_000_000
}

func cpuUsageMS() -> (user: Double, system: Double)? {
    // SELF belongs to this short-lived helper, independent of concurrent OCR children.
    var usage = rusage()
    guard getrusage(RUSAGE_SELF, &usage) == 0 else { return nil }
    return (Double(usage.ru_utime.tv_sec) * 1000 + Double(usage.ru_utime.tv_usec) / 1000,
            Double(usage.ru_stime.tv_sec) * 1000 + Double(usage.ru_stime.tv_usec) / 1000)
}

@available(macOS 12.0, *)
func recognize(_ path: String, hints: [String], profile: OCRProfile,
               metrics: inout OCRMetrics) throws -> OCRResult {
    var started = DispatchTime.now().uptimeNanoseconds
    let url = URL(fileURLWithPath: path)
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        throw OCRFailure(error: "E_OCR_IMAGE_UNAVAILABLE", message: "Cannot decode local screenshot")
    }
    metrics.image_decode_ms = elapsedMS(started)

    started = DispatchTime.now().uptimeNanoseconds
    let request = VNRecognizeTextRequest()
    request.revision = VNRecognizeTextRequestRevision2
    request.recognitionLevel = .accurate
    request.usesCPUOnly = profile.cpu_only
    request.usesLanguageCorrection = false
    request.minimumTextHeight = 0.005
    let languages = ["zh-Hans", "en-US"]
    metrics.request_setup_ms = elapsedMS(started)
    started = DispatchTime.now().uptimeNanoseconds
    let supported = try request.supportedRecognitionLanguages()
    guard languages.allSatisfy({ supported.contains($0) }) else {
        throw OCRFailure(
            error: "E_OCR_DEPENDENCY_UNAVAILABLE",
            message: "System Vision revision 2 cannot recognize requested Chinese/English languages"
        )
    }
    metrics.language_support_ms = elapsedMS(started)
    started = DispatchTime.now().uptimeNanoseconds
    request.recognitionLanguages = languages
    // Screenshots already have their final pixel orientation. Avoid EXIF/display transforms.
    let handler = VNImageRequestHandler(cgImage: image, orientation: .up, options: [:])
    metrics.profile = RequestProfile(
        cpu_only: request.usesCPUOnly, request_revision: request.revision,
        recognition_languages: request.recognitionLanguages,
        uses_language_correction: request.usesLanguageCorrection,
        minimum_text_height: request.minimumTextHeight
    )
    metrics.request_setup_ms += elapsedMS(started)
    started = DispatchTime.now().uptimeNanoseconds
    try handler.perform([request])
    metrics.vision_perform_ms = elapsedMS(started)

    started = DispatchTime.now().uptimeNanoseconds
    let width = Double(image.width)
    let height = Double(image.height)
    func line(_ text: String, _ confidence: Float, _ box: CGRect) -> TextLine? {
        // Vision normalizes its boundingBox with origin at the image's lower left.
        let left = max(0, min(width, Double(box.minX) * width))
        let top = max(0, min(height, (1 - Double(box.maxY)) * height))
        let right = max(0, min(width, Double(box.maxX) * width))
        let bottom = max(0, min(height, (1 - Double(box.minY)) * height))
        guard right > left, bottom > top else { return nil }
        return TextLine(text: text, confidence: confidence,
                        bounds: [left, top, right, bottom])
    }
    var lines: [TextLine] = []
    for observation in request.results ?? [] {
        guard let candidate = observation.topCandidates(1).first else { continue }
        if let original = line(candidate.string, candidate.confidence, observation.boundingBox) {
            lines.append(original)
        }
        for hint in hints where candidate.string != hint {
            var start = candidate.string.startIndex
            while let range = candidate.string.range(of: hint, range: start..<candidate.string.endIndex) {
                if let bounds = try? candidate.boundingBox(for: range),
                   let token = line(hint, candidate.confidence, bounds.boundingBox) {
                    lines.append(token)
                }
                start = range.upperBound
                if start == candidate.string.endIndex { break }
            }
        }
    }
    metrics.candidate_hints_ms = elapsedMS(started)
    return OCRResult(image_width: image.width, image_height: image.height,
                     request_revision: request.revision, recognition_languages: languages,
                     observations: lines)
}

// These intervals share the helper's monotonic clock. No cross-process offsets.
// Wall and SELF CPU deltas cover entry through stdout, excluding metrics encoding.
let processStarted = DispatchTime.now().uptimeNanoseconds
let cpuStarted = cpuUsageMS()
do {
    guard (2...4).contains(CommandLine.arguments.count) else {
        throw OCRFailure(error: "E_OCR_IMAGE_UNAVAILABLE",
                         message: "Expected screenshot path, optional hints JSON and CPU profile JSON")
    }
    guard #available(macOS 12.0, *) else {
        throw OCRFailure(error: "E_OCR_DEPENDENCY_UNAVAILABLE", message: "Vision OCR requires macOS 12+")
    }
    var hints: [String] = []
    if CommandLine.arguments.count >= 3 {
        guard let data = CommandLine.arguments[2].data(using: .utf8),
              let supplied = try? JSONDecoder().decode([String].self, from: data),
              supplied.count <= 256,
              supplied.allSatisfy({ !$0.isEmpty && $0.count <= 128 }) else {
            throw OCRFailure(error: "E_OCR_FAILED", message: "Invalid OCR token hints")
        }
        hints = Array(Set(supplied)).sorted()
    }
    var profile = OCRProfile(cpu_only: true)
    if CommandLine.arguments.count == 4 {
        guard let data = CommandLine.arguments[3].data(using: .utf8),
              let fields = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(fields.keys) == Set(["cpu_only"]),
              let supplied = try? JSONDecoder().decode(OCRProfile.self, from: data) else {
            throw OCRFailure(error: "E_OCR_FAILED",
                             message: "OCR profile requires only a cpu_only boolean; recognition stays accurate, revision 2, Chinese/English")
        }
        profile = supplied
    }
    var metrics = OCRMetrics()
    let result = try recognize(CommandLine.arguments[1], hints: hints, profile: profile, metrics: &metrics)
    let serializationStarted = DispatchTime.now().uptimeNanoseconds
    let data = try JSONEncoder().encode(result)
    metrics.serialization_ms = elapsedMS(serializationStarted)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0A]))
    metrics.wall_ms = elapsedMS(processStarted)
    if let before = cpuStarted, let after = cpuUsageMS() {
        metrics.cpu_user_ms = max(0, after.user - before.user)
        metrics.cpu_system_ms = max(0, after.system - before.system)
    }
    // Optional diagnostics never change the primary stdout OCRResult protocol.
    if let encoded = try? JSONEncoder().encode(metrics) {
        var line = Data("PHONE_AGENT_OCR_METRICS ".utf8)
        line.append(encoded)
        line.append(0x0A)
        FileHandle.standardError.write(line)
    }
} catch {
    let failure = (error as? OCRFailure) ?? OCRFailure(error: "E_OCR_FAILED", message: String(describing: error))
    if let data = try? JSONEncoder().encode(failure) {
        FileHandle.standardError.write(data)
        FileHandle.standardError.write(Data([0x0A]))
    }
    exit(1)
}
