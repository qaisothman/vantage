//
//  ClaudeChatViews.swift
//  Vantage
//
//  Ask Claude as a chat, with image upload.
//  The server keeps the last 12 h of questions as the conversation (agent.py), so the thread here = the recent
//  GENERAL answers from bridge_docs 'ai' + the message in flight. A picture (chart, broker screen, news) is
//  downscaled to <= 1400 px JPEG and sent with the question (bridge_requests.image -> Claude sees it).
//

import SwiftUI
import Combine
import PhotosUI
import ImageIO
import UniformTypeIdentifiers

// MARK: - Store

struct ChatTurn: Identifiable, Equatable {
    let id: String
    let question: String
    var answer: String?
    var failed = false
    let at: Date?
    var hadImage = false
    var images: [Data] = []             // only for the message sent from this device (up to 4)
    var actions: [String] = []
}

@MainActor
final class ClaudeChatStore: ObservableObject {
    static let shared = ClaudeChatStore()
    @Published private(set) var pending: ChatTurn?
    @Published private(set) var asking = false

    /// Recent GENERAL Q&As (oldest first) + the one in flight.
    func turns(_ doc: BDAIDoc?) -> [ChatTurn] {
        var out: [ChatTurn] = (doc?.answers ?? []).filter { $0.symbol == "GENERAL" }.prefix(12).reversed().map {
            ChatTurn(id: $0.id, question: $0.question ?? "", answer: $0.answer, at: parseStamp($0.at),
                     hadImage: $0.image ?? false, actions: $0.actions ?? [])
        }
        if let p = pending, !out.contains(where: { $0.question == p.question && p.answer != nil }) { out.append(p) }
        return out
    }

    func send(_ text: String, images: [Data]) {
        let q = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard (!q.isEmpty || !images.isEmpty), !asking else { return }
        let question = q.isEmpty ? (images.count > 1 ? "What do you make of these pictures?" : "What do you make of this picture?") : q
        asking = true
        pending = ChatTurn(id: UUID().uuidString, question: question, answer: nil, at: Date(),
                           hadImage: !images.isEmpty, images: images)
        // one picture = base64 text; several = a JSON list of base64 strings (the server reads both)
        let encoded = images.map { $0.base64EncodedString() }
        let b64: String? = encoded.isEmpty ? nil : encoded.count == 1 ? encoded[0]
            : (try? JSONSerialization.data(withJSONObject: encoded)).flatMap { String(data: $0, encoding: .utf8) }
        Task {
            let r = await BridgeAsk.run(kind: "ask", symbol: "GENERAL", note: question, timeout: 240, image: b64)
            pending?.answer = r.message.isEmpty ? "No answer came back — try again." : r.message
            pending?.failed = !r.ok || r.message.isEmpty
            asking = false
            await ClaudeStore.shared.load()
        }
    }
}

/// Picture -> JPEG <= 1400 px on the long side (ImageIO: same code on iPhone and Mac).
func chatJPEG(_ data: Data, maxPixel: Int = 1400) -> Data? {
    guard let src = CGImageSourceCreateWithData(data as CFData, nil) else { return nil }
    let opts: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
                                 kCGImageSourceCreateThumbnailWithTransform: true,
                                 kCGImageSourceThumbnailMaxPixelSize: maxPixel]
    guard let cg = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) else { return nil }
    let out = NSMutableData()
    guard let dst = CGImageDestinationCreateWithData(out, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
    CGImageDestinationAddImage(dst, cg, [kCGImageDestinationLossyCompressionQuality: 0.72] as CFDictionary)
    return CGImageDestinationFinalize(dst) ? out as Data : nil
}

func chatThumb(_ data: Data) -> Image? {
    guard let src = CGImageSourceCreateWithData(data as CFData, nil),
          let cg = CGImageSourceCreateThumbnailAtIndex(src, 0, [kCGImageSourceCreateThumbnailFromImageAlways: true,
                                                               kCGImageSourceCreateThumbnailWithTransform: true,
                                                               kCGImageSourceThumbnailMaxPixelSize: 600] as CFDictionary)
    else { return nil }
    return Image(decorative: cg, scale: 1)
}

// MARK: - Markdown that reads well

/// Claude's light markdown as blocks: headings, paragraphs, bullet and numbered lists with real indents.
struct ClaudeMarkdown: View {
    let text: String
    var size: CGFloat = 15

    private enum Block: Hashable { case heading(String), para(String), bullet(String), number(String, String), gap }

    private var blocks: [Block] {
        var out: [Block] = []
        for raw in text.components(separatedBy: "\n") {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty { if out.last != .gap { out.append(.gap) }; continue }
            if line.hasPrefix("#") {
                out.append(.heading(line.trimmingCharacters(in: CharacterSet(charactersIn: "# ")))); continue
            }
            if line.hasPrefix("- ") || line.hasPrefix("* ") || line.hasPrefix("• ") {
                out.append(.bullet(String(line.dropFirst(2)))); continue
            }
            if let dot = line.firstIndex(of: "."), line[..<dot].allSatisfy(\.isNumber), !line[..<dot].isEmpty,
               line.index(after: dot) < line.endIndex, line[line.index(after: dot)] == " " {
                out.append(.number(String(line[..<dot]), String(line[line.index(dot, offsetBy: 2)...]))); continue
            }
            // a whole line in bold reads as a heading ("**What I'd do:**")
            if line.hasPrefix("**"), line.hasSuffix("**") || line.hasSuffix("**:"), line.count < 80 {
                out.append(.heading(line.replacingOccurrences(of: "**", with: ""))); continue
            }
            out.append(.para(line))
        }
        while out.last == .gap { out.removeLast() }
        return out
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { _, b in
                switch b {
                case .heading(let t):
                    Text(t).font(.system(size: size, weight: .bold)).padding(.top, 4)
                case .para(let t):
                    claudeText(t).font(.system(size: size)).lineSpacing(3)
                case .bullet(let t):
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Circle().fill(Color.vantageGreen.opacity(0.8)).frame(width: 5, height: 5).offset(y: -2)
                        claudeText(t).font(.system(size: size)).lineSpacing(3)
                    }
                    .padding(.leading, 2)
                case .number(let n, let t):
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text("\(n).").font(.system(size: size - 1, weight: .semibold, design: .rounded))
                            .foregroundStyle(Color.vantageGreen).frame(minWidth: 16, alignment: .trailing)
                        claudeText(t).font(.system(size: size)).lineSpacing(3)
                    }
                case .gap:
                    Spacer().frame(height: 4)
                }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
        .textSelection(.enabled)
    }
}

// MARK: - Chat screen

struct ClaudeChatView: View {
    @ObservedObject private var chat = ClaudeChatStore.shared
    @ObservedObject private var ai = ClaudeStore.shared
    @Environment(\.dismiss) private var dismiss
    var startFocused = false
    /// Opened from a ticker page: the composer starts with "About XYZ: " so Claude reads that ticker's context.
    var prefill: String? = nil

    var body: some View {
        let turns = chat.turns(ai.doc)
        VStack(spacing: 0) {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 22) {
                        if turns.isEmpty { emptyState }
                        ForEach(turns) { t in TurnView(turn: t).id(t.id) }
                        Color.clear.frame(height: 4).id("bottom")
                    }
                    .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 10)
                    .readableWidth()
                }
                .scrollDismissesKeyboard(.interactively)
                .onAppear { proxy.scrollTo("bottom", anchor: .bottom) }
                .onChange(of: turns.count) { _, _ in withAnimation { proxy.scrollTo("bottom", anchor: .bottom) } }
                .onChange(of: chat.asking) { _, _ in withAnimation { proxy.scrollTo("bottom", anchor: .bottom) } }
            }
            ChatComposer(startFocused: startFocused || prefill != nil, prefill: prefill)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Claude")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .toolbar {
            ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } }
        }
        .task { await ai.load() }
    }

    private var emptyState: some View {
        VStack(alignment: .leading, spacing: 10) {
            Image(systemName: "sparkles").font(.system(size: 28)).foregroundStyle(Color.vantageGreen)
            Text("Ask about the market, a stock, or your money.").font(.system(size: 17, weight: .semibold))
            Text("Claude reads your accounts, orders, the market status and the news. It can prepare orders and alerts — every order still waits for your tap. Attach a chart or a screenshot with the photo button.")
                .font(.system(size: 14)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
        .padding(.top, 30)
    }
}

private struct TurnView: View {
    let turn: ChatTurn

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            // the owner's message: right-aligned bubble (+ picture)
            HStack {
                Spacer(minLength: 48)
                VStack(alignment: .trailing, spacing: 6) {
                    if !turn.images.isEmpty {
                        HStack(spacing: 6) {
                            ForEach(Array(turn.images.enumerated()), id: \.offset) { _, d in
                                if let img = chatThumb(d) {
                                    img.resizable().scaledToFill()
                                        .frame(width: turn.images.count == 1 ? 220 : 100, height: turn.images.count == 1 ? 220 : 100)
                                        .clipShape(RoundedRectangle(cornerRadius: 14))
                                }
                            }
                        }
                    } else if turn.hadImage {
                        Label("Picture attached", systemImage: "photo").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    Text(turn.question).font(.system(size: 15)).foregroundStyle(.white)
                        .padding(.horizontal, 14).padding(.vertical, 10)
                        .background(Color.vantageGreen.opacity(0.28), in: RoundedRectangle(cornerRadius: 18))
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            // Claude: full width, no bubble, readable type
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "sparkles").font(.system(size: 13, weight: .semibold)).foregroundStyle(Color.vantageGreen)
                    .frame(width: 26, height: 26).background(Color.vantageGreen.opacity(0.14), in: Circle())
                VStack(alignment: .leading, spacing: 10) {
                    if let a = turn.answer {
                        if turn.failed {
                            Text(a).font(.system(size: 14)).foregroundStyle(Color.vantageRed)
                        } else {
                            ClaudeMarkdown(text: mainText(a))
                            let acts = actions(a)
                            if !acts.isEmpty { ActionsCard(lines: acts) }
                        }
                        if let at = turn.at {
                            Text(at, format: .dateTime.weekday(.abbreviated).hour().minute())
                                .font(.system(size: 11)).foregroundStyle(.tertiary)
                        }
                    } else {
                        ThinkingDots()
                    }
                }
            }
        }
    }

    /// "Done in the system:" is shown as its own card, not as text.
    private func mainText(_ a: String) -> String {
        // Claude writes "**Done in the system:**": trim the "**" the split leaves on both sides
        (a.components(separatedBy: "Done in the system:").first ?? a).trimmingCharacters(in: CharacterSet(charactersIn: "* \n"))
    }
    private func actions(_ a: String) -> [String] {
        let parts = a.components(separatedBy: "Done in the system:")
        guard parts.count > 1 else { return turn.actions }
        return parts[1].components(separatedBy: "\n").map { $0.trimmingCharacters(in: CharacterSet(charactersIn: "-•* ")) }
            .filter { !$0.isEmpty }
    }
}

private struct ActionsCard: View {
    let lines: [String]
    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            Text("DONE IN THE SYSTEM").font(.system(size: 11, weight: .heavy)).foregroundStyle(.secondary)
            ForEach(Array(lines.enumerated()), id: \.offset) { _, l in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Image(systemName: icon(l)).font(.system(size: 12)).foregroundStyle(Color.vantageGreen)
                    Text(prettyContracts(l)).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.vantageCard, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(Color.vantageBorder))
    }
    private func icon(_ l: String) -> String {
        let u = l.uppercased()
        if u.hasPrefix("ALERT") { return "bell.badge" }
        if u.hasPrefix("WITHDRAWN") { return "xmark.circle" }
        if u.hasPrefix("STOP") { return "shield.lefthalf.filled" }
        if u.contains("WATCHLIST") { return "star" }
        return "checkmark.circle"
    }
}

private struct ThinkingDots: View {
    @State private var phase = 0
    private let timer = Timer.publish(every: 0.45, on: .main, in: .common).autoconnect()
    var body: some View {
        HStack(spacing: 8) {
            HStack(spacing: 4) {
                ForEach(0..<3) { i in
                    Circle().fill(Color.secondary).frame(width: 6, height: 6).opacity(phase % 3 == i ? 1 : 0.3)
                }
            }
            Text("Reading your accounts, the market and the news…").font(.system(size: 13)).foregroundStyle(.secondary)
        }
        .padding(.top, 4)
        .onReceive(timer) { _ in phase += 1 }
    }
}

// MARK: - Composer (used in the chat and on the home card)

struct ChatComposer: View {
    @ObservedObject private var chat = ClaudeChatStore.shared
    @FocusState private var focused: Bool
    @State private var text = ""
    @State private var picked: [PhotosPickerItem] = []
    @State private var images: [Data] = []
    @State private var loadingImage = false
    var startFocused = false
    var prefill: String? = nil
    var onSend: (() -> Void)? = nil

    private var canSend: Bool { !chat.asking && (!text.trimmingCharacters(in: .whitespaces).isEmpty || !images.isEmpty) }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !images.isEmpty {
                HStack(spacing: 10) {
                    ForEach(Array(images.enumerated()), id: \.offset) { i, d in
                        if let img = chatThumb(d) {
                            ZStack(alignment: .topTrailing) {
                                img.resizable().scaledToFill().frame(width: 64, height: 64)
                                    .clipShape(RoundedRectangle(cornerRadius: 10))
                                Button {
                                    images.remove(at: i)
                                    if i < picked.count { picked.remove(at: i) }
                                } label: {
                                    Image(systemName: "xmark.circle.fill").font(.system(size: 18))
                                        .foregroundStyle(.white, .black.opacity(0.7))
                                }
                                .buttonStyle(.plain).offset(x: 6, y: -6)
                            }
                        }
                    }
                    Spacer()
                }
            }
            HStack(alignment: .bottom, spacing: 10) {
                PhotosPicker(selection: $picked, maxSelectionCount: 4, matching: .images) {
                    Group {
                        if loadingImage { ProgressView().controlSize(.small) }
                        else { Image(systemName: "photo.badge.plus").font(.system(size: 19)) }
                    }
                    .frame(width: 38, height: 38)
                    .background(Color.white.opacity(0.08), in: Circle())
                }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                TextField(chat.asking ? "Claude is answering…" : "Message Claude", text: $text, axis: .vertical)
                    .focused($focused)
                    .font(.system(size: 16)).lineLimit(1...6)
                    .padding(.horizontal, 14).padding(.vertical, 10)
                    .background(Color.white.opacity(0.07), in: RoundedRectangle(cornerRadius: 20))
                Button(action: send) {
                    Image(systemName: "arrow.up").font(.system(size: 16, weight: .bold))
                        .foregroundStyle(canSend ? Color.black : Color.secondary)
                        .frame(width: 38, height: 38)
                        .background(canSend ? Color.vantageGreen : Color.white.opacity(0.08), in: Circle())
                }
                .buttonStyle(.plain).disabled(!canSend)
                .keyboardShortcut(.return, modifiers: .command)
            }
        }
        .padding(.horizontal, 14).padding(.top, 10).padding(.bottom, 10)
        .background(.ultraThinMaterial)
        .keyboardDone($focused)
        .onAppear {
            if let p = prefill, text.isEmpty { text = p }
            if startFocused { focused = true }
        }
        .onChange(of: picked) { _, items in
            loadingImage = true
            Task {
                var out: [Data] = []
                for item in items.prefix(4) {
                    if let raw = try? await item.loadTransferable(type: Data.self), let j = chatJPEG(raw) { out.append(j) }
                }
                images = out
                loadingImage = false
            }
        }
    }

    private func send() {
        guard canSend else { return }
        chat.send(text, images: images)
        text = ""; images = []; picked = []; focused = false
        onSend?()
    }
}
