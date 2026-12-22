// hermes-display: list and stream a macOS display, app or window. Contract: docs/plans/0025-host-display.md
import AppKit
import ScreenCaptureKit
import CoreImage
import CoreMedia
import ImageIO
import IOKit.pwr_mgt
import Carbon.HIToolbox

func log(_ s: String) { FileHandle.standardError.write(Data((s + "\n").utf8)) }

// MARK: output

let out = DispatchQueue(label: "out")  // the only writer of stdout

func writeAll(_ d: Data) -> Bool {
    d.withUnsafeBytes { buf in
        guard var p = buf.baseAddress else { return true }
        var n = d.count
        while n > 0 {
            let r = write(1, p, n)
            if r < 0 { if errno == EINTR { continue }; return false }
            p += r; n -= r
        }
        return true
    }
}

func record(_ type: UInt8, _ payload: Data) -> Data {
    var rec = Data([type])
    var len = UInt32(payload.count).bigEndian
    withUnsafeBytes(of: &len) { rec.append(contentsOf: $0) }
    return rec + payload
}

func send(_ type: UInt8, _ payload: Data) {
    let rec = record(type, payload)
    out.async { if !writeAll(rec) { exitClean() } }
}

func json(_ o: Any) -> Data { (try? JSONSerialization.data(withJSONObject: o, options: [.sortedKeys])) ?? Data("{}".utf8) }

func fail(_ msg: String) -> Never {
    let rec = record(0x53, json(["type": "error", "message": msg]))
    out.sync { _ = writeAll(rec) }
    exitClean()
}

// MARK: windows

struct Win { var id: CGWindowID; var pid: pid_t; var layer: Int; var title: String; var b: CGRect }

// CGWindowList is front-to-back
func cgWins(_ o: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements], _ rel: CGWindowID = kCGNullWindowID) -> [Win] {
    let a = (CGWindowListCopyWindowInfo(o, rel) as? [[String: Any]]) ?? []
    return a.compactMap { d in
        guard let id = d[kCGWindowNumber as String] as? CGWindowID,
              let pid = d[kCGWindowOwnerPID as String] as? pid_t,
              let bd = d[kCGWindowBounds as String] as? NSDictionary,
              let b = CGRect(dictionaryRepresentation: bd as CFDictionary),
              (d[kCGWindowAlpha as String] as? Double ?? 1) > 0.01 else { return nil }
        return Win(id: id, pid: pid, layer: d[kCGWindowLayer as String] as? Int ?? 0,
                   title: d[kCGWindowName as String] as? String ?? "", b: b)
    }
}

func activeDisplays() -> [CGDirectDisplayID] {
    var ids = [CGDirectDisplayID](repeating: 0, count: 16)
    var n: UInt32 = 0
    CGGetActiveDisplayList(16, &ids, &n)
    return Array(ids.prefix(Int(n)))
}

func isLocked() -> Bool {
    (CGSessionCopyCurrentDictionary() as? [String: Any])?["CGSSessionScreenIsLocked"] as? Bool ?? false
}

// MARK: list

func list() {
    let screen = CGPreflightScreenCaptureAccess()
    var displays: [[String: Any]] = [], apps: [[String: Any]] = []
    if screen {
        for (i, id) in activeDisplays().enumerated() {
            let b = CGDisplayBounds(id)
            displays.append(["id": "display:\(id)", "title": "Display \(i + 1)", "width": Int(b.width), "height": Int(b.height)])
        }
        var order: [String] = [], byApp: [String: [String: Any]] = [:]
        for w in cgWins() where w.layer == 0 && w.b.width >= 80 && w.b.height >= 80 {
            guard let a = NSRunningApplication(processIdentifier: w.pid), a.activationPolicy == .regular,
                  let bid = a.bundleIdentifier else { continue }
            if byApp[bid] == nil {
                byApp[bid] = ["id": "app:\(bid)", "name": a.localizedName ?? bid, "windows": [[String: Any]]()]
                order.append(bid)
            }
            var ws = byApp[bid]!["windows"] as! [[String: Any]]
            ws.append(["id": "window:\(w.id)", "title": w.title.isEmpty ? (a.localizedName ?? bid) : w.title,
                       "width": Int(w.b.width), "height": Int(w.b.height)])
            byApp[bid]!["windows"] = ws
        }
        apps = order.map { byApp[$0]! }
    }
    let o: [String: Any] = ["permissions": ["screen": screen, "input": AXIsProcessTrusted()], "locked": isLocked(),
                            "displays": displays, "apps": apps]
    print(String(decoding: json(o), as: UTF8.self))
}

// MARK: input

final class Input: @unchecked Sendable {
    let src = CGEventSource(stateID: .hidSystemState)
    let q = DispatchQueue(label: "input")
    let lock = NSLock()
    var rect = CGRect.zero
    var pids: Set<pid_t> = [], windowID: CGWindowID? = nil   // empty pids: display target, no focus handling
    var isDown = false, last = CGPoint.zero

    func setRect(_ r: CGRect) { lock.lock(); rect = r; lock.unlock() }

    func point(_ m: [String: Any]) -> CGPoint? {
        guard let x = (m["x"] as? NSNumber)?.doubleValue, let y = (m["y"] as? NSNumber)?.doubleValue else { return nil }
        lock.lock(); let r = rect; lock.unlock()
        return CGPoint(x: r.minX + min(max(x, 0), 1) * r.width, y: r.minY + min(max(y, 0), 1) * r.height)
    }

    func mouse(_ t: CGEventType, _ p: CGPoint, _ b: CGMouseButton = .left, n: Int64 = 1) {
        guard let e = CGEvent(mouseEventSource: src, mouseType: t, mouseCursorPosition: p, mouseButton: b) else { return }
        e.setIntegerValueField(.mouseEventClickState, value: n)
        e.post(tap: .cghidEventTap)
        lock.lock()
        last = p
        if t == .leftMouseDown { isDown = true } else if t == .leftMouseUp { isDown = false }
        lock.unlock()
    }

    func releaseMouse() {
        lock.lock(); let d = isDown, p = last; lock.unlock()
        if d { mouse(.leftMouseUp, p) }
    }

    // MARK: focus. Keystrokes and clicks must never reach another app.

    func isFront() -> Bool {
        guard let f = NSWorkspace.shared.frontmostApplication, pids.contains(f.processIdentifier) else { return false }
        guard let id = windowID else { return true }
        return cgWins().first { $0.layer == 0 && pids.contains($0.pid) }?.id == id
    }

    func bringToFront() {
        for pid in pids {
            NSRunningApplication(processIdentifier: pid)?.activate()
            let ax = AXUIElementCreateApplication(pid)
            AXUIElementSetAttributeValue(ax, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
            guard let id = windowID, let b = cgWins([.optionIncludingWindow], id).first?.b else { continue }
            var ref: CFTypeRef?
            guard AXUIElementCopyAttributeValue(ax, kAXWindowsAttribute as CFString, &ref) == .success,
                  let ws = ref as? [AXUIElement] else { continue }
            for w in ws where axFrame(w).map({ abs($0.minX - b.minX) < 3 && abs($0.minY - b.minY) < 3 && abs($0.width - b.width) < 3 }) == true {
                AXUIElementPerformAction(w, kAXRaiseAction as CFString)
                AXUIElementSetAttributeValue(w, kAXMainAttribute as CFString, kCFBooleanTrue)
            }
        }
    }

    func axFrame(_ w: AXUIElement) -> CGRect? {
        var p: CFTypeRef?, s: CFTypeRef?
        guard AXUIElementCopyAttributeValue(w, kAXPositionAttribute as CFString, &p) == .success,
              AXUIElementCopyAttributeValue(w, kAXSizeAttribute as CFString, &s) == .success else { return nil }
        var pt = CGPoint.zero, sz = CGSize.zero
        AXValueGetValue(p as! AXValue, .cgPoint, &pt); AXValueGetValue(s as! AXValue, .cgSize, &sz)
        return CGRect(origin: pt, size: sz)
    }

    func ensureFront() -> Bool {
        if pids.isEmpty || isFront() { return true }
        bringToFront()
        for _ in 0..<20 { usleep(50_000); if isFront() { return true } }
        return false
    }

    // The topmost window under the point must belong to the target app (a covering window would eat the click).
    // Layers from 1000 up are the cursor, shielding and screen overlays, which do not take clicks.
    func hit(_ p: CGPoint) -> Bool {
        if pids.isEmpty { return true }
        guard let w = cgWins().first(where: { ((0..<20).contains($0.layer) || (100..<1000).contains($0.layer)) && $0.b.contains(p) }) else { return true }
        return pids.contains(w.pid)
    }

    // MARK: keys

    static let named: [String: CGKeyCode] = [
        "return": 36, "escape": 53, "tab": 48, "delete": 51, "forward_delete": 117, "space": 49, "up": 126, "down": 125,
        "left": 123, "right": 124, "home": 115, "end": 119, "page_up": 116, "page_down": 121]

    func key(_ code: CGKeyCode, _ flags: CGEventFlags) {
        for d in [true, false] {
            let e = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: d)
            e?.flags = flags
            e?.post(tap: .cghidEventTap)
        }
    }

    func unicode(_ s: [UniChar], _ flags: CGEventFlags = []) {
        for d in [true, false] {
            let e = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: d)
            e?.flags = flags
            e?.keyboardSetUnicodeString(stringLength: s.count, unicodeString: s)
            e?.post(tap: .cghidEventTap)
        }
    }

    func type(_ s: String) {
        var chunk: [UniChar] = []
        func flush() { if !chunk.isEmpty { unicode(chunk); chunk = [] } }
        for sc in s.unicodeScalars {
            if sc == "\n" { flush(); key(36, []); continue }
            if sc == "\t" { flush(); key(48, []); continue }
            let u = Array(String(sc).utf16)   // a scalar is never split across chunks
            if chunk.count + u.count > 20 { flush() }
            chunk += u
        }
        flush()
    }

    // Keycode (and whether shift is needed) that produces ch on the current ASCII-capable layout. TIS needs main.
    func lookup(_ ch: String) -> (CGKeyCode, Bool)? {
        DispatchQueue.main.sync {
            guard let srcRef = TISCopyCurrentASCIICapableKeyboardLayoutInputSource()?.takeRetainedValue(),
                  let raw = TISGetInputSourceProperty(srcRef, kTISPropertyUnicodeKeyLayoutData) else { return nil }
            let data = Unmanaged<CFData>.fromOpaque(raw).takeUnretainedValue()
            let layout = unsafeBitCast(CFDataGetBytePtr(data), to: UnsafePointer<UCKeyboardLayout>.self)
            let kbd = UInt32(src?.keyboardType ?? 0)
            for shift in [false, true] {
                for code in 0..<128 {
                    var dead: UInt32 = 0, len = 0
                    var chars = [UniChar](repeating: 0, count: 4)
                    let st = UCKeyTranslate(layout, UInt16(code), UInt16(kUCKeyActionDown), shift ? UInt32(shiftKey >> 8) & 0xFF : 0,
                                            kbd, OptionBits(kUCKeyTranslateNoDeadKeysBit), &dead, 4, &len, &chars)
                    if st == noErr, len > 0, String(utf16CodeUnits: chars, count: len) == ch { return (CGKeyCode(code), shift) }
                }
            }
            return nil
        }
    }

    func handle(_ m: [String: Any]) {
        guard AXIsProcessTrusted(), let t = m["t"] as? String else { return }
        let p = point(m)
        switch t {
        case "move":
            if let p = p { mouse(.mouseMoved, p) }
        case "drag":
            if let p = p, isDown { mouse(.leftMouseDragged, p) }   // not down: the press was dropped
        case "up":
            if let p = p, isDown { mouse(.leftMouseUp, p) }
        case "click", "down", "scroll":
            guard let p = p, ensureFront(), hit(p) else { return }
            mouse(.mouseMoved, p)
            if t == "down" { mouse(.leftMouseDown, p) }
            else if t == "click" {
                let right = m["b"] as? String == "right"
                let n = (m["n"] as? NSNumber)?.int64Value ?? 1
                mouse(right ? .rightMouseDown : .leftMouseDown, p, right ? .right : .left, n: n)
                mouse(right ? .rightMouseUp : .leftMouseUp, p, right ? .right : .left, n: n)
            } else {
                let dx = (m["dx"] as? NSNumber)?.doubleValue ?? 0, dy = (m["dy"] as? NSNumber)?.doubleValue ?? 0
                CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2, wheel1: Int32(dy.rounded()),
                        wheel2: Int32(dx.rounded()), wheel3: 0)?.post(tap: .cghidEventTap)
            }
        case "text":
            guard let s = m["s"] as? String, ensureFront() else { return }
            type(s)
        case "key":
            guard let k = m["k"] as? String, ensureFront() else { return }
            var f: CGEventFlags = []
            for x in m["m"] as? [String] ?? [] {
                switch x { case "cmd": f.insert(.maskCommand); case "shift": f.insert(.maskShift)
                case "opt": f.insert(.maskAlternate); case "ctrl": f.insert(.maskControl); default: break }
            }
            if let c = Input.named[k] { key(c, f) }
            else if k.count == 1 {
                if f.isEmpty { type(k) }
                else if let (c, shift) = lookup(k) { if shift { f.insert(.maskShift) }; key(c, f) }
                else { unicode(Array(k.utf16), f) }
            }
        default: break
        }
    }
}

let input = Input()

func exitClean() -> Never {
    input.releaseMouse()
    exit(0)
}

// MARK: capture

final class Streamer: NSObject, SCStreamOutput, SCStreamDelegate, @unchecked Sendable {
    struct Geo { var rect: CGRect; var title: String; var display: CGDirectDisplayID }

    let target: String, maxEdge: CGFloat
    let flow = DispatchQueue(label: "flow")   // sample callbacks, flow control and encoding
    let ci = CIContext()
    let srgb = CGColorSpace(name: CGColorSpace.sRGB)!
    var inflight = 0
    var pending: CVPixelBuffer?
    var stream: SCStream?
    var content: SCShareableContent!
    var scWindow: SCWindow?, scApp: SCRunningApplication?
    var kind = "", ident = "", appName = ""
    var capKey = "", lastState = ""

    init(target: String, max: Int) {
        self.target = target; maxEdge = CGFloat(max)
        super.init()
        let parts = target.split(separator: ":", maxSplits: 1).map(String.init)
        if parts.count == 2 { kind = parts[0]; ident = parts[1] }
    }

    // MARK: flow control

    func stream(_ s: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sb.isValid,
              let arr = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let raw = arr.first?[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete,
              let pb = CMSampleBufferGetImageBuffer(sb) else { return }
        if inflight < 2 { inflight += 1; encode(pb) } else { pending = pb }   // only the newest waits
    }

    func ack() {
        flow.async {
            self.inflight = max(0, self.inflight - 1)
            if self.inflight < 2, let p = self.pending { self.pending = nil; self.inflight += 1; self.encode(p) }
        }
    }

    func encode(_ pb: CVPixelBuffer) {
        let opt = CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String)
        if let d = ci.jpegRepresentation(of: CIImage(cvPixelBuffer: pb), colorSpace: srgb, options: [opt: 0.6]) {
            send(0x4A, d)
        } else { inflight -= 1 }
    }

    func stream(_ s: SCStream, didStopWithError e: Error) { fail("The capture stopped: \(e.localizedDescription)") }

    // MARK: geometry (global points, origin top-left)

    var pids: Set<pid_t> {
        Set(NSRunningApplication.runningApplications(withBundleIdentifier: ident).map { $0.processIdentifier })
    }

    func geometry() -> Geo? {
        switch kind {
        case "display":
            guard let id = CGDirectDisplayID(ident), let i = activeDisplays().firstIndex(of: id) else { return nil }
            return Geo(rect: CGDisplayBounds(id), title: "Display \(i + 1)", display: id)
        case "window":
            guard let id = CGWindowID(ident), let w = cgWins([.optionIncludingWindow], id).first(where: { $0.id == id }) else { return nil }
            let app = NSRunningApplication(processIdentifier: w.pid)?.localizedName ?? ""
            return Geo(rect: w.b, title: w.title.isEmpty ? app : w.title, display: 0)
        default:
            let p = pids
            let ws = cgWins().filter { p.contains($0.pid) && ($0.layer == 0 || $0.layer >= 100) && $0.b.width >= 40 && $0.b.height >= 40 }
            guard let first = ws.first else { return nil }
            let u = ws.dropFirst().reduce(first.b) { $0.union($1.b) }
            let mid = CGPoint(x: u.midX, y: u.midY)
            let ds = activeDisplays()
            guard let d = ds.first(where: { CGDisplayBounds($0).contains(mid) }) ?? ds.first else { return nil }
            let r = u.intersection(CGDisplayBounds(d))
            return r.isNull || r.isEmpty ? nil : Geo(rect: r, title: appName, display: d)
        }
    }

    func build(_ g: Geo) -> (SCContentFilter, SCStreamConfiguration)? {
        let c = SCStreamConfiguration()
        let filter: SCContentFilter
        switch kind {
        case "display":
            guard let d = content.displays.first(where: { $0.displayID == g.display }) else { return nil }
            filter = SCContentFilter(display: d, excludingWindows: [])
        case "window":
            guard let w = scWindow else { return nil }
            filter = SCContentFilter(desktopIndependentWindow: w)
            c.ignoreShadowsSingleWindow = true   // frame == window bounds, so input maps exactly
        default:
            guard let d = content.displays.first(where: { $0.displayID == g.display }), let a = scApp else { return nil }
            filter = SCContentFilter(display: d, including: [a], exceptingWindows: [])
            let o = CGDisplayBounds(g.display).origin
            c.sourceRect = g.rect.offsetBy(dx: -o.x, dy: -o.y)
        }
        let scale = CGFloat(SCShareableContent.info(for: filter).pointPixelScale)
        let f = min(1, maxEdge / (max(g.rect.width, g.rect.height) * scale))
        c.width = max(2, Int((g.rect.width * scale * f).rounded()))
        c.height = max(2, Int((g.rect.height * scale * f).rounded()))
        c.minimumFrameInterval = CMTime(value: 1, timescale: 20)
        c.showsCursor = true
        c.pixelFormat = kCVPixelFormatType_32BGRA
        c.queueDepth = 5
        return (filter, c)
    }

    func state(_ g: Geo) {
        let s: [String: Any] = ["type": "state", "target": target, "title": g.title, "width": Int(g.rect.width),
                                "height": Int(g.rect.height), "input": AXIsProcessTrusted(), "locked": isLocked()]
        let d = json(s)
        let str = String(decoding: d, as: UTF8.self)
        if str != lastState { lastState = str; send(0x53, d) }
    }

    // MARK: run

    func start() async {
        if !CGPreflightScreenCaptureAccess() { fail("Screen Recording permission is missing on the host.") }
        var aid: IOPMAssertionID = 0, nid: IOPMAssertionID = 0
        IOPMAssertionDeclareUserActivity("hermes-display" as CFString, kIOPMUserActiveLocal, &aid)
        IOPMAssertionCreateWithName(kIOPMAssertPreventUserIdleDisplaySleep as CFString, IOPMAssertionLevel(kIOPMAssertionLevelOn),
                                    "hermes-display streaming" as CFString, &nid)
        do { content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false) }
        catch { fail("Could not read the screen content: \(error.localizedDescription)") }

        switch kind {
        case "display": if CGDirectDisplayID(ident) == nil { fail("Unknown display.") }
        case "window":
            guard let id = CGWindowID(ident), let w = content.windows.first(where: { $0.windowID == id }) else { fail("That window is not available.") }
            scWindow = w
            input.windowID = id
            if let pid = w.owningApplication?.processID { input.pids = [pid] }
        case "app":
            scApp = content.applications.first { $0.bundleIdentifier == ident }
            appName = scApp?.applicationName ?? ident
            guard scApp != nil else { fail("That app is not running.") }
            input.pids = pids
        default: fail("Unknown target.")
        }
        guard let g = geometry() else { fail(kind == "app" ? "\(appName) has no open window." : "That \(kind) is not available.") }
        guard let (f, c) = build(g) else { fail("Could not start the capture.") }
        input.setRect(g.rect)
        capKey = key(g)
        let s = SCStream(filter: f, configuration: c, delegate: self)
        stream = s
        do {
            try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: flow)
            state(g)
            try await s.startCapture()
        } catch { fail("Could not start the capture: \(error.localizedDescription)") }

        while true {
            try? await Task.sleep(nanoseconds: 500_000_000)
            await poll()
        }
    }

    func key(_ g: Geo) -> String { kind == "app" ? "\(g.rect)\(g.display)" : "\(g.rect.size)" }

    func poll() async {
        guard let g = geometry() else {
            fail(kind == "app" ? "\(appName) has no open window any more." : "The \(kind) was closed.")
        }
        input.setRect(g.rect)
        state(g)
        let k = key(g)
        guard k != capKey else { return }
        capKey = k
        if kind == "app", content.displays.first(where: { $0.displayID == g.display }) == nil,
           let c = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false) { content = c }
        guard let (f, c) = build(g) else { return }
        if kind == "app" { try? await stream?.updateContentFilter(f) }
        try? await stream?.updateConfiguration(c)
    }
}

// MARK: main

let args = CommandLine.arguments
switch args.count > 1 ? args[1] : "" {
case "list":
    list()
case "stream":
    func opt(_ n: String) -> String? { args.firstIndex(of: n).flatMap { $0 + 1 < args.count ? args[$0 + 1] : nil } }
    guard let t = opt("--target") else { log("usage: hermes-display stream --target <id> [--max <px>]"); exit(2) }
    signal(SIGPIPE, SIG_IGN)
    NSApplication.shared.setActivationPolicy(.accessory)
    let s = Streamer(target: t, max: min(max(Int(opt("--max") ?? "") ?? 1920, 640), 3840))
    Thread.detachNewThread {
        while let line = readLine() {
            guard let m = (try? JSONSerialization.jsonObject(with: Data(line.utf8))) as? [String: Any] else { continue }
            if m["t"] as? String == "ack" { s.ack() } else { input.q.async { input.handle(m) } }
        }
        exitClean()   // stdin EOF
    }
    Task { await s.start() }
    NSApplication.shared.run()
default:
    log("usage: hermes-display list | stream --target <id> [--max <px>]")
    exit(2)
}
