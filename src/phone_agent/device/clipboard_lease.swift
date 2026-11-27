// A process-local pasteboard lease. Snapshot bytes and replacement text never
// leave memory. stdout contains only status/count metadata; stdin carries text.
import AppKit
import Dispatch
import Foundation
import Darwin

signal(SIGPIPE, SIG_IGN)

@discardableResult
func emit(_ metadata: [String: Any]) -> Bool {
    guard var data = try? JSONSerialization.data(withJSONObject: metadata) else { return false }
    data.append(10)
    return data.withUnsafeBytes { bytes in
        guard let address = bytes.baseAddress else { return false }
        return Darwin.write(STDOUT_FILENO, address, bytes.count) == bytes.count
    }
}

struct Request: Decodable { let text: String }
guard let line = readLine(), let input = line.data(using: .utf8),
      let request = try? JSONDecoder().decode(Request.self, from: input) else {
    emit(["status": "error", "reason": "invalid_request"])
    exit(1)
}

let pasteboard = NSPasteboard.general
let originalCount = pasteboard.changeCount
// Copy every representation now, including custom/binary formats. A missing
// promised representation fails before changing the pasteboard.
var snapshot: [[(NSPasteboard.PasteboardType, Data)]] = []
for item in pasteboard.pasteboardItems ?? [] {
    var representations: [(NSPasteboard.PasteboardType, Data)] = []
    for type in item.types {
        guard let bytes = item.data(forType: type) else {
            emit(["status": "error", "reason": "snapshot_type_unavailable"])
            exit(1)
        }
        representations.append((type, Data(bytes)))
    }
    snapshot.append(representations)
}
guard pasteboard.changeCount == originalCount else {
    emit(["status": "error", "reason": "pasteboard_changed_during_snapshot"])
    exit(1)
}
let snapshotItemCount = snapshot.count
let snapshotTypeCount = snapshot.reduce(0) { $0 + $1.count }

var writtenCount: Int? = nil
var finished = false
func finish(_ reason: String) -> Never {
    guard !finished else { exit(1) }
    finished = true
    guard let ownedCount = writtenCount else {
        emit(["status": "error", "reason": "write_not_completed"])
        exit(1)
    }
    let current = pasteboard.changeCount
    guard current == ownedCount else {
        emit(["status": "skipped", "reason": "pasteboard_changed", "changeCount": current,
              "writtenChangeCount": ownedCount])
        exit(0)
    }
    // NSPasteboard exposes changeCount, not an atomic compare-and-swap API.
    // Check ownership immediately before the restoration operations.
    let restored = snapshot.map { representations -> NSPasteboardItem in
        let item = NSPasteboardItem()
        for (type, bytes) in representations { item.setData(bytes, forType: type) }
        return item
    }
    guard pasteboard.changeCount == ownedCount else {
        emit(["status": "skipped", "reason": "pasteboard_changed", "changeCount": pasteboard.changeCount,
              "writtenChangeCount": ownedCount])
        exit(0)
    }
    pasteboard.clearContents()
    let success = restored.isEmpty || pasteboard.writeObjects(restored)
    emit(["status": success ? "restored" : "error", "reason": success ? reason : "restore_failed",
          "changeCount": pasteboard.changeCount, "writtenChangeCount": ownedCount,
          "itemCount": snapshotItemCount, "typeCount": snapshotTypeCount])
    exit(success ? 0 : 1)
}

// EOF is the normal Python release. Signals give bounded Python cleanup a
// cooperative restoration path before any forced process termination.
signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
let interrupt = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
term.setEventHandler { finish("terminated") }
interrupt.setEventHandler { finish("interrupted") }
term.resume()
interrupt.resume()

pasteboard.clearContents()
let wrote = pasteboard.setString(request.text, forType: .string)
writtenCount = pasteboard.changeCount
guard wrote else { finish("write_failed") }
guard emit(["status": "ready", "changeCount": writtenCount!, "itemCount": snapshotItemCount,
            "typeCount": snapshotTypeCount]) else { finish("stdout_closed") }

DispatchQueue.global(qos: .utility).async {
    let command = readLine()
    let reason = command == nil ? "eof" : (command == "release" ? "release" : "invalid_release")
    DispatchQueue.main.async { finish(reason) }
}
dispatchMain()
