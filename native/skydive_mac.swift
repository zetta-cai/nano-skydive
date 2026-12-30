import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

// MARK: - JSON Helpers

func printJSON(_ value: Any) {
    if let data = try? JSONSerialization.data(withJSONObject: value, options: []),
       let str = String(data: data, encoding: .utf8) {
        print(str)
        fflush(stdout)
    }
}

func fail(_ message: String, code: Int32 = 1) -> Never {
    printJSON(["ok": false, "error": message])
    exit(code)
}

func screenMetrics() -> [String: Any] {
    let bounds = CGDisplayBounds(CGMainDisplayID())
    let scale = NSScreen.main?.backingScaleFactor ?? 2.0
    return [
        "width": Int(bounds.width),
        "height": Int(bounds.height),
        "scale": Double(scale),
    ]
}

func currentCursor() -> CGPoint {
    if let event = CGEvent(source: nil) {
        return event.location
    }
    return CGPoint(x: -1, y: -1)
}

// MARK: - Permissions

func cmdPermissions() {
    let axTrusted = AXIsProcessTrusted()
    let screenAccess = CGPreflightScreenCaptureAccess()
    let front = NSWorkspace.shared.frontmostApplication
    printJSON([
        "ok": true,
        "accessibility": axTrusted,
        "screen_recording": screenAccess,
        "screen": screenMetrics(),
        "frontmost_app": front?.localizedName ?? "",
    ])
}

// MARK: - Capture

func cmdCapture(args: [String]) {
    guard let outPath = args.first else {
        fail("Usage: skydive-mac capture <output_path>")
    }
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    let ext = (outPath as NSString).pathExtension.lowercased()
    let imgType = (ext == "jpg" || ext == "jpeg") ? "jpg" : "png"
    proc.arguments = ["-x", "-t", imgType, outPath]
    do {
        try proc.run()
        proc.waitUntilExit()
    } catch {
        fail("Failed to launch screencapture: \(error.localizedDescription)")
    }
    if proc.terminationStatus != 0 {
        fail("screencapture exited with status \(proc.terminationStatus). Ensure Screen Recording permission is granted.")
    }
    let cursor = currentCursor()
    let front = NSWorkspace.shared.frontmostApplication
    printJSON([
        "ok": true,
        "path": outPath,
        "screen": screenMetrics(),
        "cursor": ["x": Int(cursor.x), "y": Int(cursor.y)],
        "frontmost_app": front?.localizedName ?? "",
        "bundle_id": front?.bundleIdentifier ?? "",
        "pid": front?.processIdentifier ?? 0,
    ])
}

// MARK: - Accessibility Tree

let interactiveRoles: Set<String> = [
    "AXButton",
    "AXTextField",
    "AXTextArea",
    "AXSecureTextField",
    "AXSearchField",
    "AXComboBox",
    "AXPopUpButton",
    "AXMenuButton",
    "AXMenuItem",
    "AXCheckBox",
    "AXRadioButton",
    "AXLink",
    "AXTab",
    "AXSlider",
    "AXIncrementor",
    "AXDisclosureTriangle",
    "AXOutlineRow",
    "AXRow",
    "AXCell",
    "AXSwitch",
]

func axAttr(_ element: AXUIElement, _ attr: String) -> AnyObject? {
    var value: AnyObject?
    let err = AXUIElementCopyAttributeValue(element, attr as CFString, &value)
    return err == .success ? value : nil
}

func axString(_ element: AXUIElement, _ attr: String) -> String {
    if let s = axAttr(element, attr) as? String {
        return s.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    return ""
}

func axBool(_ element: AXUIElement, _ attr: String, defaultVal: Bool = false) -> Bool {
    if let n = axAttr(element, attr) as? NSNumber {
        return n.boolValue
    }
    return defaultVal
}

func axFrame(_ element: AXUIElement) -> CGRect? {
    guard let posVal = axAttr(element, kAXPositionAttribute),
          let sizeVal = axAttr(element, kAXSizeAttribute) else {
        return nil
    }
    var point = CGPoint.zero
    var size = CGSize.zero
    guard AXValueGetType(posVal as! AXValue) == .cgPoint,
          AXValueGetType(sizeVal as! AXValue) == .cgSize,
          AXValueGetValue(posVal as! AXValue, .cgPoint, &point),
          AXValueGetValue(sizeVal as! AXValue, .cgSize, &size) else {
        return nil
    }
    return CGRect(origin: point, size: size)
}

func axActions(_ element: AXUIElement) -> [String] {
    var names: CFArray?
    if AXUIElementCopyActionNames(element, &names) == .success, let arr = names as? [String] {
        return arr
    }
    return []
}

func cmdAxTree(args: [String]) {
    var maxNodes = 120
    var maxDepth = 12
    var i = 0
    while i < args.count {
        if args[i] == "--max-nodes", i + 1 < args.count, let v = Int(args[i + 1]) {
            maxNodes = v
            i += 2
        } else if args[i] == "--max-depth", i + 1 < args.count, let v = Int(args[i + 1]) {
            maxDepth = v
            i += 2
        } else {
            i += 1
        }
    }

    guard AXIsProcessTrusted() else {
        printJSON([
            "ok": false,
            "error": "Accessibility permission not granted",
            "elements": [],
        ])
        return
    }

    guard let front = NSWorkspace.shared.frontmostApplication else {
        printJSON(["ok": true, "app_name": "", "bundle_id": "", "pid": 0, "window_title": "", "elements": []])
        return
    }

    let screenBounds = CGDisplayBounds(CGMainDisplayID())
    let appElement = AXUIElementCreateApplication(front.processIdentifier)

    var windowTitle = ""
    var root: AXUIElement = appElement
    if let focusedWindow = axAttr(appElement, kAXFocusedWindowAttribute) {
        let win = focusedWindow as! AXUIElement
        windowTitle = axString(win, kAXTitleAttribute)
        root = win
    }

    var results: [[String: Any]] = []
    var visitedCount = 0
    let maxVisited = 2500

    func traverse(_ node: AXUIElement, depth: Int) {
        if depth > maxDepth || results.count >= maxNodes || visitedCount >= maxVisited {
            return
        }
        visitedCount += 1

        let role = axString(node, kAXRoleAttribute)
        let subrole = axString(node, kAXSubroleAttribute)
        let enabled = axBool(node, kAXEnabledAttribute, defaultVal: true)
        let focused = axBool(node, kAXFocusedAttribute, defaultVal: false)

        if enabled, let frame = axFrame(node) {
            let validSize = frame.width >= 6 && frame.height >= 6 && frame.width <= screenBounds.width * 1.1 && frame.height <= screenBounds.height * 1.1
            let onScreen = frame.intersects(screenBounds)
            if validSize && onScreen {
                let actions = axActions(node)
                let clickableAction = actions.contains("AXPress") || actions.contains("AXConfirm") || actions.contains("AXOpen")
                let isInteractive = interactiveRoles.contains(role) || (role == "AXStaticText" && clickableAction) || (role == "AXGroup" && clickableAction)

                if isInteractive {
                    let isPassword = (role == "AXSecureTextField" || subrole == "AXSecureTextField")
                    let title = axString(node, kAXTitleAttribute)
                    let desc = axString(node, kAXDescriptionAttribute)
                    let help = axString(node, kAXHelpAttribute)
                    let rawVal = isPassword ? "<REDACTED>" : axString(node, kAXValueAttribute)
                    let value = String(rawVal.prefix(80))

                    let label = !title.isEmpty ? title : (!desc.isEmpty ? desc : (!value.isEmpty ? value : help))

                    // Keep elements with either a label, text input role, or explicit pressable button role
                    let isInput = role == "AXTextField" || role == "AXTextArea" || role == "AXSearchField" || role == "AXSecureTextField" || role == "AXComboBox"
                    if !label.isEmpty || isInput || role == "AXButton" || role == "AXCheckBox" || role == "AXSwitch" {
                        results.append([
                            "role": role,
                            "subrole": subrole,
                            "title": String(title.prefix(80)),
                            "description": String(desc.prefix(80)),
                            "label": String(label.prefix(80)),
                            "value": value,
                            "x": Int(frame.origin.x),
                            "y": Int(frame.origin.y),
                            "width": Int(frame.size.width),
                            "height": Int(frame.size.height),
                            "focused": focused,
                            "is_password": isPassword,
                        ])
                    }
                }
            }
        }

        if let children = axAttr(node, kAXChildrenAttribute) as? [AXUIElement] {
            for child in children {
                if results.count >= maxNodes || visitedCount >= maxVisited {
                    break
                }
                traverse(child, depth: depth + 1)
            }
        }
    }

    traverse(root, depth: 0)

    printJSON([
        "ok": true,
        "app_name": front.localizedName ?? "",
        "bundle_id": front.bundleIdentifier ?? "",
        "pid": front.processIdentifier,
        "window_title": windowTitle,
        "screen": screenMetrics(),
        "elements": results,
    ])
}

// MARK: - Mouse & Keyboard Actions

func cmdCursor() {
    let pt = currentCursor()
    printJSON(["ok": true, "x": Int(pt.x), "y": Int(pt.y)])
}

func checkFailsafeCorner(_ threshold: CGFloat) {
    guard threshold > 0 else { return }
    let pt = currentCursor()
    if pt.x >= 0 && pt.y >= 0 && pt.x <= threshold && pt.y <= threshold {
        fail("EMERGENCY_FAILSAFE_CORNER: cursor is in top-left failsafe corner (\(Int(pt.x)), \(Int(pt.y)))", code: 42)
    }
}

func postMouseEvent(_ type: CGEventType, point: CGPoint, button: CGMouseButton, clickState: Int64 = 1) {
    guard let ev = CGEvent(mouseEventSource: nil, mouseType: type, mouseCursorPosition: point, mouseButton: button) else {
        fail("Failed to create CGEvent for mouse action")
    }
    ev.setIntegerValueField(.mouseEventClickState, value: clickState)
    ev.post(tap: .cghidEventTap)
}

func cmdMove(args: [String]) {
    guard args.count >= 2, let x = Double(args[0]), let y = Double(args[1]) else {
        fail("Usage: skydive-mac move <x> <y>")
    }
    checkFailsafeCorner(5)
    let pt = CGPoint(x: x, y: y)
    postMouseEvent(.mouseMoved, point: pt, button: .left)
    printJSON(["ok": true, "x": Int(x), "y": Int(y)])
}

func cmdClick(args: [String]) {
    guard args.count >= 2, let x = Double(args[0]), let y = Double(args[1]) else {
        fail("Usage: skydive-mac click <x> <y> [--button left|right] [--clicks 1|2]")
    }
    checkFailsafeCorner(5)
    var button: CGMouseButton = .left
    var downType: CGEventType = .leftMouseDown
    var upType: CGEventType = .leftMouseUp
    var clicks = 1

    var i = 2
    while i < args.count {
        if args[i] == "--button", i + 1 < args.count {
            if args[i + 1] == "right" {
                button = .right
                downType = .rightMouseDown
                upType = .rightMouseUp
            }
            i += 2
        } else if args[i] == "--clicks", i + 1 < args.count, let c = Int(args[i + 1]) {
            clicks = max(1, min(3, c))
            i += 2
        } else {
            i += 1
        }
    }

    let pt = CGPoint(x: x, y: y)
    postMouseEvent(.mouseMoved, point: pt, button: button)
    usleep(10_000)
    for clickIdx in 1...clicks {
        postMouseEvent(downType, point: pt, button: button, clickState: Int64(clickIdx))
        usleep(12_000)
        postMouseEvent(upType, point: pt, button: button, clickState: Int64(clickIdx))
        usleep(15_000)
    }
    printJSON(["ok": true, "x": Int(x), "y": Int(y), "clicks": clicks])
}

func cmdDrag(args: [String]) {
    guard args.count >= 4,
          let x1 = Double(args[0]), let y1 = Double(args[1]),
          let x2 = Double(args[2]), let y2 = Double(args[3]) else {
        fail("Usage: skydive-mac drag <x1> <y1> <x2> <y2>")
    }
    checkFailsafeCorner(5)
    let start = CGPoint(x: x1, y: y1)
    let end = CGPoint(x: x2, y: y2)
    postMouseEvent(.mouseMoved, point: start, button: .left)
    usleep(30_000)
    postMouseEvent(.leftMouseDown, point: start, button: .left)
    let steps = 12
    for step in 1...steps {
        let t = Double(step) / Double(steps)
        let cur = CGPoint(x: x1 + (x2 - x1) * t, y: y1 + (y2 - y1) * t)
        postMouseEvent(.leftMouseDragged, point: cur, button: .left)
        usleep(18_000)
    }
    postMouseEvent(.leftMouseUp, point: end, button: .left)
    printJSON(["ok": true, "from": [Int(x1), Int(y1)], "to": [Int(x2), Int(y2)]])
}

func cmdScroll(args: [String]) {
    guard args.count >= 4,
          let x = Double(args[0]), let y = Double(args[1]),
          let dx = Int32(args[2]), let dy = Int32(args[3]) else {
        fail("Usage: skydive-mac scroll <x> <y> <dx> <dy>")
    }
    checkFailsafeCorner(5)
    let pt = CGPoint(x: x, y: y)
    postMouseEvent(.mouseMoved, point: pt, button: .left)
    usleep(20_000)
    guard let ev = CGEvent(scrollWheelEvent2Source: nil, units: .line, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0) else {
        fail("Failed to create scroll CGEvent")
    }
    ev.post(tap: .cghidEventTap)
    printJSON(["ok": true, "x": Int(x), "y": Int(y), "dx": dx, "dy": dy])
}

func cmdType(args: [String]) {
    guard let text = args.first else {
        fail("Usage: skydive-mac type <text>")
    }
    checkFailsafeCorner(5)
    let utf16 = Array(text.utf16)
    let chunkSize = 20
    var idx = 0
    while idx < utf16.count {
        let end = min(idx + chunkSize, utf16.count)
        let slice = Array(utf16[idx..<end])
        guard let down = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
              let up = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) else {
            fail("Failed to create keyboard CGEvent")
        }
        slice.withUnsafeBufferPointer { buf in
            down.keyboardSetUnicodeString(stringLength: buf.count, unicodeString: buf.baseAddress)
            up.keyboardSetUnicodeString(stringLength: buf.count, unicodeString: buf.baseAddress)
        }
        down.post(tap: .cghidEventTap)
        usleep(12_000)
        up.post(tap: .cghidEventTap)
        usleep(12_000)
        idx = end
    }
    printJSON(["ok": true, "length": text.count])
}

let keyCodeMap: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36, "enter": 36,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45,
    "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50, "backspace": 51, "delete": 51,
    "escape": 53, "esc": 53, "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100, "f9": 101,
    "f11": 103, "f10": 109, "f12": 111, "home": 115, "pageup": 116, "forwarddelete": 117,
    "f4": 118, "end": 119, "f2": 120, "pagedown": 121, "f1": 122,
    "left": 123, "right": 124, "down": 125, "up": 126,
]

func cmdHotkey(args: [String]) {
    guard let combo = args.first else {
        fail("Usage: skydive-mac hotkey <combo> (e.g. cmd+c, cmd+shift+p, return)")
    }
    checkFailsafeCorner(5)
    let parts = combo.lowercased().split(separator: "+").map { String($0).trimmingCharacters(in: .whitespaces) }
    var flags: CGEventFlags = []
    var mainKey: CGKeyCode?

    for part in parts {
        switch part {
        case "cmd", "command", "meta", "super":
            flags.insert(.maskCommand)
        case "ctrl", "control":
            flags.insert(.maskControl)
        case "alt", "opt", "option":
            flags.insert(.maskAlternate)
        case "shift":
            flags.insert(.maskShift)
        default:
            if let code = keyCodeMap[part] {
                mainKey = code
            } else {
                fail("Unknown key in hotkey combo: '\(part)'")
            }
        }
    }

    guard let keyCode = mainKey else {
        fail("No main key specified in hotkey combo: '\(combo)'")
    }
    guard let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) else {
        fail("Failed to create hotkey CGEvent")
    }
    down.flags = flags
    up.flags = flags
    down.post(tap: .cghidEventTap)
    usleep(30_000)
    up.post(tap: .cghidEventTap)
    printJSON(["ok": true, "combo": combo])
}

func cmdFocusApp(args: [String]) {
    guard let appName = args.first else {
        fail("Usage: skydive-mac focus-app <app_name>")
    }
    let lower = appName.lowercased()
    // Only match real foreground GUI apps (.regular), never invisible XPC helpers like LinkedNotesUIService!
    let regularApps = NSWorkspace.shared.runningApplications.filter { $0.activationPolicy == .regular }
    for app in regularApps {
        let name = (app.localizedName ?? "").lowercased()
        let bundle = (app.bundleIdentifier ?? "").lowercased()
        if name == lower || bundle == lower {
            app.activate(options: [])
            printJSON(["ok": true, "app": app.localizedName ?? appName, "method": "activate"])
            return
        }
    }
    for app in regularApps {
        let name = (app.localizedName ?? "").lowercased()
        if name.contains(lower) {
            app.activate(options: [])
            printJSON(["ok": true, "app": app.localizedName ?? appName, "method": "activate"])
            return
        }
    }
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    proc.arguments = ["-a", appName]
    do {
        try proc.run()
        proc.waitUntilExit()
    } catch {
        fail("Failed to launch app '\(appName)': \(error.localizedDescription)")
    }
    if proc.terminationStatus != 0 {
        fail("Could not focus or launch app '\(appName)'")
    }
    printJSON(["ok": true, "app": appName, "method": "open"])
}

// MARK: - Global Killswitch Watcher (Cmd+Shift+Escape + Failsafe Corner)

func cmdWatchKillswitch(args: [String]) {
    var cornerPx: Double = 5.0
    var i = 0
    while i < args.count {
        if args[i] == "--corner-px", i + 1 < args.count, let v = Double(args[i + 1]) {
            cornerPx = v
            i += 2
        } else {
            i += 1
        }
    }

    var hotkeyActive = false
    let mask = CGEventMask(1 << CGEventType.keyDown.rawValue)
    let callback: CGEventTapCallBack = { _, type, event, _ in
        if type == .keyDown {
            let keyCode = event.getIntegerValueField(.keyboardEventKeycode)
            let flags = event.flags
            // Cmd + Shift + Escape (keyCode 53)
            if keyCode == 53 && flags.contains(.maskCommand) && flags.contains(.maskShift) {
                printJSON(["event": "killswitch", "reason": "global_hotkey_cmd_shift_esc"])
            }
        }
        return Unmanaged.passUnretained(event)
    }

    if let tap = CGEvent.tapCreate(
        tap: .cgSessionEventTap,
        place: .headInsertEventTap,
        options: .listenOnly,
        eventsOfInterest: mask,
        callback: callback,
        userInfo: nil
    ) {
        let runLoopSource = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
        CFRunLoopAddSource(CFRunLoopGetCurrent(), runLoopSource, .commonModes)
        CGEvent.tapEnable(tap: tap, enable: true)
        hotkeyActive = true
    }

    printJSON(["event": "ready", "hotkey_active": hotkeyActive, "corner_px": cornerPx])

    var inCornerLast = false
    if cornerPx > 0 {
        let timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { _ in
            let pt = currentCursor()
            let inCorner = pt.x >= 0 && pt.y >= 0 && pt.x <= cornerPx && pt.y <= cornerPx
            if inCorner && !inCornerLast {
                printJSON([
                    "event": "killswitch",
                    "reason": "failsafe_corner",
                    "x": Int(pt.x),
                    "y": Int(pt.y),
                ])
            }
            inCornerLast = inCorner
        }
        RunLoop.current.add(timer, forMode: .common)
    }

    RunLoop.current.run()
}

// MARK: - Entry Point

let cliArgs = Array(CommandLine.arguments.dropFirst())
guard let subcommand = cliArgs.first else {
    fail("Usage: skydive-mac <permissions|capture|ax-tree|cursor|move|click|drag|scroll|type|hotkey|focus-app|watch-killswitch>")
}
let subArgs = Array(cliArgs.dropFirst())

switch subcommand {
case "permissions":
    cmdPermissions()
case "capture":
    cmdCapture(args: subArgs)
case "ax-tree":
    cmdAxTree(args: subArgs)
case "cursor":
    cmdCursor()
case "move":
    cmdMove(args: subArgs)
case "click":
    cmdClick(args: subArgs)
case "drag":
    cmdDrag(args: subArgs)
case "scroll":
    cmdScroll(args: subArgs)
case "type":
    cmdType(args: subArgs)
case "hotkey":
    cmdHotkey(args: subArgs)
case "focus-app":
    cmdFocusApp(args: subArgs)
case "watch-killswitch":
    cmdWatchKillswitch(args: subArgs)
default:
    fail("Unknown subcommand: \(subcommand)")
}
