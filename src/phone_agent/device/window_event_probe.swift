// Isolated macOS diagnostic window. It records received events and controls no device.
import AppKit
import Foundation

let eventURL = URL(fileURLWithPath: CommandLine.arguments[1])
FileManager.default.createFile(atPath: eventURL.path, contents: nil)
let eventFile = try FileHandle(forWritingTo: eventURL)

func record(_ value: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: value) {
        eventFile.write(data)
        eventFile.write(Data([10]))
    }
}

class ProbeApplication: NSApplication {
    override func sendEvent(_ event: NSEvent) {
        let name: String?
        switch event.type {
        case .keyDown: name = "keydown"
        case .keyUp: name = "keyup"
        case .flagsChanged: name = "flagschanged"
        default: name = nil
        }
        if let name = name {
            // Capture before responder routing, including events without a
            // window. Do not activate the app or change its key-window state.
            let isKey = event.type == .keyDown || event.type == .keyUp
            var entry: [String: Any] = [
                "event": name, "timestamp": Date().timeIntervalSince1970,
                "event_timestamp": event.timestamp, "window_number": event.windowNumber,
                "event_window_nil": event.window == nil, "keycode": event.keyCode,
                "characters": isKey ? (event.characters ?? "") : "",
                "characters_ignoring_modifiers": isKey ? (event.charactersIgnoringModifiers ?? "") : "",
                "modifier_flags": event.modifierFlags.rawValue, "app_active": isActive,
                "key_window_number": keyWindow?.windowNumber ?? 0,
            ]
            if let cg = event.cgEvent {
                entry["source_pid"] = cg.getIntegerValueField(.eventSourceUnixProcessID)
                entry["source_userdata"] = cg.getIntegerValueField(.eventSourceUserData)
                entry["cg_timestamp"] = String(cg.timestamp)
            }
            record(entry)
        }
        super.sendEvent(event)
    }
}

class ProbeView: NSView {
    var events = 0
    override var isFlipped: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override var acceptsFirstResponder: Bool { true }
    override func draw(_ rect: NSRect) {
        NSColor(calibratedWhite: 0.96, alpha: 1).setFill()
        bounds.fill()
        let style: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 18)]
        ("Phone Agent: isolated input probe\nReceived events: \(events)" as NSString)
            .draw(at: NSPoint(x: 20, y: 20), withAttributes: style)
        NSColor.systemBlue.setStroke()
        let target = NSBezierPath(rect: NSRect(x: 70, y: 70, width: 100, height: 100))
        target.lineWidth = 3
        target.stroke()
    }
    func note(_ name: String, _ event: NSEvent) {
        events += 1
        let local = convert(event.locationInWindow, from: nil)
        var entry: [String: Any] = [
            "event": name, "timestamp": Date().timeIntervalSince1970,
            "window_number": event.windowNumber, "x": local.x, "y": local.y,
            "click_count": event.clickCount,
            "system_pressed_buttons": NSEvent.pressedMouseButtons,
            "app_active": NSApp.isActive,
        ]
        if let cg = event.cgEvent {
            entry["screen_x"] = cg.location.x
            entry["screen_y"] = cg.location.y
            entry["source_pid"] = cg.getIntegerValueField(.eventSourceUnixProcessID)
            entry["source_userdata"] = cg.getIntegerValueField(.eventSourceUserData)
            entry["cg_timestamp"] = String(cg.timestamp)
        }
        record(entry)
        needsDisplay = true
    }
    override func mouseDown(with event: NSEvent) { note("down", event) }
    override func mouseUp(with event: NSEvent) { note("up", event) }
    override func mouseDragged(with event: NSEvent) { note("dragged", event) }
    override func mouseMoved(with event: NSEvent) { note("moved", event) }
}

class ProbeDelegate: NSObject, NSApplicationDelegate {
    var window: NSWindow!
    func applicationDidFinishLaunching(_ notification: Notification) {
        window = NSWindow(contentRect: NSRect(x: 60, y: 100, width: 420, height: 360),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
        window.title = "Phone Agent Driver Probe"
        window.contentView = ProbeView(frame: NSRect(x: 0, y: 0, width: 420, height: 360))
        window.acceptsMouseMovedEvents = true
        window.isReleasedWhenClosed = false
        window.orderFront(nil)
        record(["event": "ready", "pid": ProcessInfo.processInfo.processIdentifier,
                "window_id": window.windowNumber])
        Timer.scheduledTimer(withTimeInterval: 60, repeats: false) { _ in NSApp.terminate(nil) }
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}

let application = ProbeApplication.shared
let delegate = ProbeDelegate()
application.setActivationPolicy(.regular)
application.delegate = delegate
application.run()
