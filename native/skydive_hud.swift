import AppKit
import Foundation
import SwiftUI

// MARK: - IPC Models

struct IncomingMessage: Decodable {
    let type: String
    let status: String?
    let step: Int?
    let max_steps: Int?
    let turns: Int?
    let model: String?
    let app: String?
    let mode: String?
    let dry_run: Bool?
    let enabled: Bool?
    let summary: String?
    let level: String?
    let text: String?
    let prompt: String?
    let risk: String?
}

struct LogEntry: Identifiable {
    let id = UUID()
    let level: String
    let text: String
    let time: String
}

struct SlashCommandItem: Identifiable {
    let id: String
    let command: String
    let description: String
    let icon: String
}

private let allSlashCommands: [SlashCommandItem] = [
    SlashCommandItem(id: "new", command: "/new", description: "清空历史，开启全新会话", icon: "plus.bubble"),
    SlashCommandItem(id: "compact", command: "/compact", description: "压缩历史上下文为摘要检查点", icon: "arrow.down.right.and.arrow.up.left"),
    SlashCommandItem(id: "pause", command: "/pause", description: "暂停当前执行", icon: "pause.circle"),
    SlashCommandItem(id: "resume", command: "/resume", description: "继续执行", icon: "play.circle"),
    SlashCommandItem(id: "stop", command: "/stop", description: "中止当前任务并回到待命", icon: "stop.circle"),
    SlashCommandItem(id: "mode-confirm", command: "/mode confirm", description: "高危操作确认模式（推荐）", icon: "shield.lefthalf.filled"),
    SlashCommandItem(id: "mode-strict", command: "/mode strict", description: "严格模式：每步操作都确认", icon: "lock.shield"),
    SlashCommandItem(id: "mode-auto", command: "/mode auto", description: "自动模式：仅拦截硬禁项", icon: "bolt.shield"),
    SlashCommandItem(id: "dryrun-on", command: "/dryrun on", description: "开启预演模式（只看不动手）", icon: "eye"),
    SlashCommandItem(id: "dryrun-off", command: "/dryrun off", description: "关闭预演模式（恢复实机操作）", icon: "hand.tap"),
    SlashCommandItem(id: "status", command: "/status", description: "查看当前模型与安全配置状态", icon: "info.circle"),
    SlashCommandItem(id: "quit", command: "/quit", description: "彻底关闭常驻悬浮窗", icon: "xmark.circle"),
]

func emitCommand(_ dict: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
       let str = String(data: data, encoding: .utf8) {
        print(str)
        fflush(stdout)
    }
}

// MARK: - Google / Antigravity Light-Glass Palette

private enum AgyPalette {
    static let blue = Color(red: 0.102, green: 0.451, blue: 0.910)       // #1A73E8 Google Blue
    static let indigo = Color(red: 0.314, green: 0.369, blue: 0.918)     // #505EEA Gemini Accent
    static let green = Color(red: 0.118, green: 0.557, blue: 0.243)      // #1E8E3E Google Green
    static let amber = Color(red: 0.886, green: 0.455, blue: 0.000)      // #E27400 Google Amber
    static let red = Color(red: 0.851, green: 0.188, blue: 0.145)        // #D93025 Google Red
    static let ink = Color(red: 0.125, green: 0.129, blue: 0.141)        // #202124 Primary Text
    static let inkSecondary = Color(red: 0.373, green: 0.388, blue: 0.408) // #5F6368 Secondary Text
    static let surface = Color(red: 0.976, green: 0.980, blue: 0.988)    // #F9FAFC Soft Card
    static let border = Color.black.opacity(0.09)
}

// MARK: - Observable State

final class HudViewModel: ObservableObject {
    @Published var status: String = "idle"
    @Published var step: Int = 0
    @Published var maxSteps: Int = 25
    @Published var turns: Int = 0
    @Published var model: String = "Qwen3.5-397B-A17B"
    @Published var activeApp: String = ""
    @Published var safetyMode: String = "confirm"
    @Published var dryRun: Bool = false
    @Published var summary: String = "已就绪 — 输入新任务回车立即执行"
    @Published var isExpanded: Bool = true
    @Published var logs: [LogEntry] = []
    @Published var confirmPrompt: String? = nil
    @Published var confirmRisk: String = "high"
    @Published var steeringText: String = ""

    private let formatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss"
        return f
    }()

    func apply(_ msg: IncomingMessage) {
        switch msg.type {
        case "state":
            if let s = msg.status { status = s }
            if let st = msg.step { step = st }
            if let ms = msg.max_steps { maxSteps = ms }
            if let t = msg.turns { turns = t }
            if let m = msg.model { model = m }
            if let a = msg.app { activeApp = a }
            if let sm = msg.mode { safetyMode = sm }
            if let dr = msg.dry_run { dryRun = dr }
            if let sum = msg.summary { summary = sum }
        case "log":
            if let text = msg.text, !text.isEmpty {
                let entry = LogEntry(
                    level: msg.level ?? "info",
                    text: text,
                    time: formatter.string(from: Date())
                )
                logs.append(entry)
                if logs.count > 40 {
                    logs.removeFirst(logs.count - 40)
                }
            }
        case "clear_logs":
            logs.removeAll()
        case "confirm":
            confirmPrompt = msg.prompt ?? "确认高危操作？"
            confirmRisk = msg.risk ?? "high"
            status = "confirm"
            isExpanded = true
        case "confirm_clear":
            confirmPrompt = nil
        case "quit":
            NSApp.terminate(nil)
        default:
            break
        }
    }

    func sendSteering() {
        let trimmed = steeringText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        steeringText = ""
        if confirmPrompt != nil {
            confirmPrompt = nil
            emitCommand(["cmd": "confirm_response", "approved": false, "steering": trimmed])
        } else {
            emitCommand(["cmd": "steer", "text": trimmed])
        }
    }

    func togglePause() {
        if status == "paused" {
            emitCommand(["cmd": "resume"])
        } else {
            emitCommand(["cmd": "pause"])
        }
    }

    func emergencyStop() {
        confirmPrompt = nil
        emitCommand(["cmd": "stop"])
    }

    func newSession() {
        confirmPrompt = nil
        emitCommand(["cmd": "new_session"])
    }

    func compactSession() {
        emitCommand(["cmd": "compact"])
    }

    func quitApp() {
        confirmPrompt = nil
        emitCommand(["cmd": "quit_app"])
    }

    func respondConfirm(approved: Bool) {
        confirmPrompt = nil
        emitCommand(["cmd": "confirm_response", "approved": approved])
    }

    func toggleDryRun() {
        emitCommand(["cmd": "toggle_dryrun"])
    }
}

// MARK: - Light Frosted Glass

struct VisualEffectBlur: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .popover
    var blendingMode: NSVisualEffectView.BlendingMode = .behindWindow

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = material
        view.blendingMode = blendingMode
        view.appearance = NSAppearance(named: .aqua)
        view.state = .active
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.blendingMode = blendingMode
    }
}

// MARK: - SwiftUI Views (Antigravity / Google Material Clean Style)

struct HudRootView: View {
    @ObservedObject var vm: HudViewModel

    private var statusColor: Color {
        switch vm.status {
        case "running": return AgyPalette.green
        case "thinking": return AgyPalette.blue
        case "paused", "confirm": return AgyPalette.amber
        case "stopped": return AgyPalette.red
        default: return AgyPalette.indigo
        }
    }

    private var statusLabel: String {
        switch vm.status {
        case "running": return "执行中"
        case "thinking": return "思考中"
        case "paused": return "已暂停"
        case "confirm": return "待确认"
        case "stopped": return "已中止"
        default: return "待命"
        }
    }

    private var inputPlaceholder: String {
        if vm.confirmPrompt != nil {
            return "输入替代方案以拒绝并纠偏，或点上方按钮…"
        }
        if vm.status == "idle" || vm.status == "stopped" {
            return "随时提问或下达桌面任务…（/new 新会话 · /compact 压缩）"
        }
        return "Mid-flight Steering：随时输入指令打断并转向…"
    }

    private var matchingSlashCommands: [SlashCommandItem] {
        let trimmed = vm.steeringText.trimmingCharacters(in: .whitespaces)
        guard trimmed.hasPrefix("/") else { return [] }
        let query = trimmed.lowercased()
        if query == "/" {
            return Array(allSlashCommands.prefix(8))
        }
        return Array(
            allSlashCommands
                .filter { $0.command.lowercased().hasPrefix(query) || $0.command.lowercased().contains(query.dropFirst()) }
                .prefix(6)
        )
    }

    var body: some View {
        VStack(spacing: 0) {
            // Top Capsule Bar
            HStack(spacing: 10) {
                // Antigravity Sparkle + Status Pill
                HStack(spacing: 6) {
                    Image(systemName: "sparkle")
                        .font(.system(size: 11, weight: .bold))
                        .foregroundStyle(
                            LinearGradient(
                                colors: [AgyPalette.blue, AgyPalette.indigo],
                                startPoint: .topLeading,
                                endPoint: .bottomTrailing
                            )
                        )
                    Circle()
                        .fill(statusColor)
                        .frame(width: 7, height: 7)
                    Text(statusLabel)
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundColor(statusColor)
                }
                .padding(.horizontal, 9)
                .padding(.vertical, 5)
                .background(statusColor.opacity(0.11))
                .clipShape(Capsule())

                // Title & Live Summary
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text("Skydive")
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundColor(AgyPalette.ink)
                        if vm.step > 0 {
                            Text("Step \(vm.step)/\(vm.maxSteps)")
                                .font(.system(size: 10, weight: .medium, design: .monospaced))
                                .foregroundColor(AgyPalette.inkSecondary)
                        }
                        if vm.turns > 0 {
                            Text("记忆 \(vm.turns) 轮")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundColor(AgyPalette.blue)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1)
                                .background(AgyPalette.blue.opacity(0.10))
                                .clipShape(Capsule())
                        }
                        if vm.dryRun {
                            Text("DRY-RUN")
                                .font(.system(size: 9, weight: .bold, design: .monospaced))
                                .foregroundColor(AgyPalette.amber)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1)
                                .background(AgyPalette.amber.opacity(0.14))
                                .clipShape(Capsule())
                        }
                    }
                    Text(vm.summary)
                        .font(.system(size: 11.5))
                        .foregroundColor(AgyPalette.inkSecondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }

                Spacer(minLength: 6)

                // New Session Button
                Button(action: { vm.newSession() }) {
                    Image(systemName: "plus")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundColor(AgyPalette.inkSecondary)
                        .frame(width: 26, height: 26)
                        .background(Color.black.opacity(0.05))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .help("新会话 (/new)")

                // Pause / Resume Button
                Button(action: { vm.togglePause() }) {
                    Image(systemName: vm.status == "paused" ? "play.fill" : "pause.fill")
                        .font(.system(size: 10, weight: .bold))
                        .foregroundColor(AgyPalette.ink)
                        .frame(width: 26, height: 26)
                        .background(Color.black.opacity(0.05))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .help(vm.status == "paused" ? "继续 (/resume)" : "暂停 (/pause)")

                // Emergency STOP Pill
                Button(action: { vm.emergencyStop() }) {
                    HStack(spacing: 4) {
                        Image(systemName: "stop.fill")
                            .font(.system(size: 9, weight: .bold))
                        Text("急停")
                            .font(.system(size: 11, weight: .semibold))
                    }
                    .foregroundColor(.white)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(AgyPalette.red)
                    .clipShape(Capsule())
                }
                .buttonStyle(.plain)
                .help("中止当前任务 (Cmd+Shift+Esc / 左上角)")

                // Expand / Collapse
                Button(action: { withAnimation(.easeInOut(duration: 0.15)) { vm.isExpanded.toggle() } }) {
                    Image(systemName: vm.isExpanded ? "chevron.up" : "chevron.down")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundColor(AgyPalette.inkSecondary)
                        .frame(width: 22, height: 22)
                }
                .buttonStyle(.plain)

                // Close HUD
                Button(action: { vm.quitApp() }) {
                    Image(systemName: "xmark")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundColor(AgyPalette.inkSecondary)
                        .frame(width: 22, height: 22)
                        .background(Color.black.opacity(0.04))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .help("关闭悬浮窗 (/quit)")
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)

            // Expanded Body
            if vm.isExpanded {
                Divider().background(AgyPalette.border)

                VStack(alignment: .leading, spacing: 9) {
                    // Metadata & Quick Actions Bar
                    HStack(spacing: 8) {
                        Label(vm.model, systemImage: "sparkles")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundColor(AgyPalette.inkSecondary)
                        if !vm.activeApp.isEmpty {
                            Text("·")
                                .foregroundColor(AgyPalette.inkSecondary.opacity(0.5))
                            Label(vm.activeApp, systemImage: "macwindow")
                                .font(.system(size: 10.5, weight: .medium))
                                .foregroundColor(AgyPalette.blue)
                        }
                        Spacer()

                        Button(action: { vm.compactSession() }) {
                            Text("压缩记忆")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundColor(AgyPalette.inkSecondary)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 3)
                                .background(Color.black.opacity(0.045))
                                .clipShape(Capsule())
                        }
                        .buttonStyle(.plain)
                        .help("压缩历史上下文 (/compact)")

                        Button(action: { vm.toggleDryRun() }) {
                            Text("\(vm.safetyMode)\(vm.dryRun ? " · dry" : "")")
                                .font(.system(size: 10, weight: .medium, design: .monospaced))
                                .foregroundColor(AgyPalette.inkSecondary)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 3)
                                .background(Color.black.opacity(0.045))
                                .clipShape(Capsule())
                        }
                        .buttonStyle(.plain)
                        .help("点击切换 Dry-Run 模式")
                    }

                    // Safety Confirmation Banner
                    if let prompt = vm.confirmPrompt {
                        VStack(alignment: .leading, spacing: 8) {
                            HStack(spacing: 6) {
                                Image(systemName: "exclamationmark.shield.fill")
                                    .foregroundColor(AgyPalette.amber)
                                Text("安全确认 (\(vm.confirmRisk.uppercased()))")
                                    .font(.system(size: 11.5, weight: .bold))
                                    .foregroundColor(AgyPalette.amber)
                            }
                            Text(prompt)
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundColor(AgyPalette.ink)
                                .fixedSize(horizontal: false, vertical: true)
                            HStack(spacing: 8) {
                                Button(action: { vm.respondConfirm(approved: true) }) {
                                    Text("允许执行")
                                        .font(.system(size: 11, weight: .semibold))
                                        .foregroundColor(.white)
                                        .padding(.horizontal, 12)
                                        .padding(.vertical, 5)
                                        .background(AgyPalette.blue)
                                        .clipShape(Capsule())
                                }
                                .buttonStyle(.plain)

                                Button(action: { vm.respondConfirm(approved: false) }) {
                                    Text("拒绝")
                                        .font(.system(size: 11, weight: .semibold))
                                        .foregroundColor(AgyPalette.ink)
                                        .padding(.horizontal, 12)
                                        .padding(.vertical, 5)
                                        .background(Color.black.opacity(0.07))
                                        .clipShape(Capsule())
                                }
                                .buttonStyle(.plain)

                                Text("或在下方输入替代方案")
                                    .font(.system(size: 10.5))
                                    .foregroundColor(AgyPalette.inkSecondary)
                            }
                        }
                        .padding(10)
                        .background(AgyPalette.amber.opacity(0.09))
                        .overlay(
                            RoundedRectangle(cornerRadius: 12)
                                .stroke(AgyPalette.amber.opacity(0.35), lineWidth: 1)
                        )
                        .cornerRadius(12)
                    }

                    // Clean Activity Feed
                    ScrollViewReader { proxy in
                        ScrollView {
                            LazyVStack(alignment: .leading, spacing: 5) {
                                ForEach(vm.logs) { entry in
                                    HStack(alignment: .top, spacing: 6) {
                                        Text(entry.time)
                                            .font(.system(size: 9.5, design: .monospaced))
                                            .foregroundColor(AgyPalette.inkSecondary.opacity(0.65))
                                        Text(entry.text)
                                            .font(.system(size: 11.5))
                                            .foregroundColor(logColor(entry.level))
                                            .textSelection(.enabled)
                                            .fixedSize(horizontal: false, vertical: true)
                                    }
                                    .id(entry.id)
                                }
                            }
                        }
                        .frame(height: 112)
                        .onChange(of: vm.logs.count) { _, _ in
                            if let last = vm.logs.last {
                                proxy.scrollTo(last.id, anchor: .bottom)
                            }
                        }
                    }
                    .padding(10)
                    .background(AgyPalette.surface)
                    .overlay(
                        RoundedRectangle(cornerRadius: 12)
                            .stroke(AgyPalette.border, lineWidth: 1)
                    )
                    .cornerRadius(12)

                    // Slash-Command Autocomplete Popup (when typing `/`)
                    if !matchingSlashCommands.isEmpty {
                        VStack(alignment: .leading, spacing: 2) {
                            ForEach(matchingSlashCommands) { item in
                                Button(action: {
                                    vm.steeringText = item.command
                                    vm.sendSteering()
                                }) {
                                    HStack(spacing: 8) {
                                        Image(systemName: item.icon)
                                            .font(.system(size: 11))
                                            .foregroundColor(AgyPalette.blue)
                                            .frame(width: 16)
                                        Text(item.command)
                                            .font(.system(size: 11.5, weight: .semibold, design: .monospaced))
                                            .foregroundColor(AgyPalette.ink)
                                        Text(item.description)
                                            .font(.system(size: 11))
                                            .foregroundColor(AgyPalette.inkSecondary)
                                            .lineLimit(1)
                                        Spacer()
                                    }
                                    .padding(.horizontal, 10)
                                    .padding(.vertical, 5)
                                    .background(Color.white.opacity(0.65))
                                    .cornerRadius(8)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                        .padding(6)
                        .background(AgyPalette.surface)
                        .overlay(
                            RoundedRectangle(cornerRadius: 12)
                                .stroke(AgyPalette.blue.opacity(0.22), lineWidth: 1)
                        )
                        .cornerRadius(12)
                    }

                    // Google / Antigravity Pill Input Bar
                    HStack(spacing: 8) {
                        TextField(inputPlaceholder, text: $vm.steeringText)
                            .textFieldStyle(.plain)
                            .font(.system(size: 12.5))
                            .foregroundColor(AgyPalette.ink)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 8)
                            .background(Color.white)
                            .overlay(
                                RoundedRectangle(cornerRadius: 18)
                                    .stroke(AgyPalette.blue.opacity(0.28), lineWidth: 1)
                            )
                            .cornerRadius(18)
                            .onSubmit { vm.sendSteering() }

                        Button(action: { vm.sendSteering() }) {
                            Image(systemName: "arrow.up")
                                .font(.system(size: 12, weight: .bold))
                                .foregroundColor(.white)
                                .frame(width: 30, height: 30)
                                .background(AgyPalette.blue)
                                .clipShape(Circle())
                        }
                        .buttonStyle(.plain)
                        .help("发送任务或实时纠偏")
                    }
                }
                .padding(.horizontal, 14)
                .padding(.bottom, 13)
                .padding(.top, 9)
            }
        }
        .frame(width: 530)
        .background(VisualEffectBlur(material: .popover, blendingMode: .behindWindow))
        .background(Color.white.opacity(0.86))
        .clipShape(RoundedRectangle(cornerRadius: 20, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 20, style: .continuous)
                .stroke(AgyPalette.border, lineWidth: 1)
        )
    }

    private func logColor(_ level: String) -> Color {
        switch level {
        case "action": return AgyPalette.green
        case "warn": return AgyPalette.amber
        case "error": return AgyPalette.red
        case "steer": return AgyPalette.blue
        default: return AgyPalette.ink
        }
    }
}

// MARK: - Floating Non-Capturing NSPanel

final class FloatingHudPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: FloatingHudPanel!
    let vm = HudViewModel()

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupEditMenu()
        let contentView = NSHostingView(rootView: HudRootView(vm: vm))

        let width: CGFloat = 530
        let height: CGFloat = 310
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        // Dock at bottom-right by default so it never covers browser address bars or app toolbars at top-center
        let originX = screenFrame.maxX - width - 20
        let originY = screenFrame.minY + 24

        panel = FloatingHudPanel(
            contentRect: NSRect(x: originX, y: originY, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .floating
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.isMovableByWindowBackground = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        // Exclude HUD from screencapture so the VLM never sees or clicks its own overlay!
        panel.sharingType = .none
        panel.contentView = contentView
        panel.orderFrontRegardless()

        emitCommand(["cmd": "ready"])
        startStdinReader()
    }

    /// Install standard macOS Edit menu so Cmd+C / Cmd+V / Cmd+X / Cmd+A / Cmd+Z work in TextField.
    private func setupEditMenu() {
        let mainMenu = NSMenu()
        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)

        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    private func startStdinReader() {
        DispatchQueue.global(qos: .userInteractive).async { [weak self] in
            while let line = readLine(strippingNewline: true) {
                guard let data = line.data(using: .utf8),
                      let msg = try? JSONDecoder().decode(IncomingMessage.self, from: data) else {
                    continue
                }
                DispatchQueue.main.async {
                    if msg.type == "click_through" {
                        let enabled = msg.enabled ?? false
                        self?.panel.ignoresMouseEvents = enabled
                        if enabled {
                            self?.panel.resignKey()
                            NSApp.deactivate()
                        }
                    } else {
                        self?.vm.apply(msg)
                    }
                }
            }
            DispatchQueue.main.async {
                NSApp.terminate(nil)
            }
        }
    }
}

// MARK: - Entry Point

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
