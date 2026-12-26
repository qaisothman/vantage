//
//  AIViews.swift
//  Vantage
//
//  Claude on the server (ibkr_bridge/ai.py -> bridge_docs 'ai'): what it is doing (reviews of real-money orders,
//  the 07:15 / 16:45 brief, headline filter, weekly evaluation), this month's spend vs the cap, and "Ask Claude"
//  about any ticker (bridge_requests kind 'ask' -> a researched answer in ~30 s).
//

import SwiftUI
import Combine
import Supabase

struct BDAIDoc: Decodable {
    struct Spend: Decodable { let month: String; let usd: Double; let cap: Double; let calls: Int }
    struct Brief: Decodable { let at: String?; let headline: String? }
    struct Review: Decodable, Identifiable {
        var id: String { (symbol ?? "") + (at ?? "") }
        let at: String?; let verdict: String?; let note: String?; let symbol: String?
    }
    struct Answer: Decodable, Identifiable {
        var id: String { symbol + (at ?? "") }
        let symbol: String; let question: String?; let answer: String; let at: String?
        let image: Bool?; let actions: [String]?
    }
    let asOf: String?
    let keySet: Bool
    let off: String?                 // why Claude does nothing right now; nil = it is on
    let enabled: Bool
    let spend: Spend
    let lastBrief: [String: Brief]?
    let reviews: [Review]?
    let answers: [Answer]?
    let weekly: Brief?
    let jobs: [String]?
}

@MainActor
final class ClaudeStore: ObservableObject {
    static let shared = ClaudeStore()
    @Published private(set) var doc: BDAIDoc?
    @Published private(set) var loaded = false
    private struct Row: Decodable { let doc: BDAIDoc }

    func load() async {
        let r: [Row]? = try? await SupabaseConfig.client.from("bridge_docs")
            .select("doc").eq("kind", value: "ai").limit(1).execute().value
        if let d = r?.first?.doc { doc = d }
        loaded = true
    }
    var tileValue: String {
        guard let d = doc else { return "—" }
        if !d.keySet { return "needs key" }
        return String(format: "$%.0f / $%.0f", d.spend.usd, d.spend.cap)
    }
}

func reviewColor(_ v: String?) -> Color {
    v == "ok" ? .vantageGreen : v == "skip" ? .vantageRed : (v == "check" || v == "fix") ? .orange : .secondary
}

struct ClaudeView: View {
    @ObservedObject private var store = ClaudeStore.shared

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let d = store.doc {
                    BDCard {
                        HStack {
                            Text("CLAUDE ON THE SERVER").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                            Spacer()
                            BDBadge(text: d.off == nil ? "ON" : "OFF", color: d.off == nil ? .vantageGreen : .vantageRed)
                        }
                        if let off = d.off {
                            Text("Claude is off: \(off)")
                                .font(.system(size: 12)).fixedSize(horizontal: false, vertical: true)
                        }
                        let frac = d.spend.cap > 0 ? min(1, d.spend.usd / d.spend.cap) : 0
                        HStack(spacing: 8) {
                            Text(String(format: "$%.2f this month · alert at $%.0f (the hard stop is the Anthropic Console limit)", d.spend.usd, d.spend.cap))
                                .font(.system(size: 12, design: .monospaced))
                            Spacer()
                            Text("\(d.spend.calls) calls").font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                        ProgressView(value: frac).tint(frac > 0.8 ? .orange : .vantageGreen)
                        DisclosureGroup("What it does") {
                            VStack(alignment: .leading, spacing: 4) {
                                ForEach(d.jobs ?? [], id: \.self) { j in
                                    Label(j, systemImage: "checkmark").font(.system(size: 11)).foregroundStyle(.secondary)
                                }
                            }
                        }
                        .font(.system(size: 11, weight: .semibold)).tint(Color.secondary)
                    }
                    AskClaudeCard(symbol: nil)
                    if let b = d.lastBrief, !b.isEmpty {
                        NavigationLink { NewsView() } label: {
                            BDCard {
                                Text("LATEST BRIEF").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                                // Newest brief first
                                let keys = ["am", "pm"].filter { b[$0]?.headline != nil }
                                    .sorted { (parseStamp(b[$0]?.at) ?? .distantPast) > (parseStamp(b[$1]?.at) ?? .distantPast) }
                                ForEach(keys, id: \.self) { k in
                                    if let x = b[k], let h = x.headline {
                                        Text(h).font(.system(size: 14, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                                        Text((k == "am" ? "Pre-market · " : "After the close · ") + shortStamp(x.at))
                                            .font(.system(size: 12)).foregroundStyle(.secondary)
                                    }
                                }
                            }
                        }
                        .buttonStyle(.plain)
                    }
                    if let rs = d.reviews, !rs.isEmpty {
                        BDCard {
                            Text("ORDER REVIEWS").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                            ForEach(rs) { r in
                                VStack(alignment: .leading, spacing: 2) {
                                    HStack(spacing: 6) {
                                        Text(r.symbol ?? "").font(.system(size: 13, weight: .bold, design: .monospaced))
                                        BDBadge(text: (r.verdict ?? "—").uppercased(), color: reviewColor(r.verdict))
                                        Spacer()
                                        Text(shortStamp(r.at)).font(.system(size: 10)).foregroundStyle(.secondary)
                                    }
                                    Text(r.note ?? "").font(.system(size: 11)).foregroundStyle(.secondary)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                                .padding(.vertical, 2)
                            }
                        }
                    }
                    if let w = d.weekly, let h = w.headline {
                        BDCard {
                            Text("WEEKLY EVALUATION").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                            Text(h).font(.system(size: 12)).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    if let ans = d.answers, !ans.isEmpty {
                        BDCard {
                            Text("RECENT ANSWERS").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
                            ForEach(ans) { a in
                                DisclosureGroup {
                                    claudeText(a.answer).font(.system(size: 12)).fixedSize(horizontal: false, vertical: true)
                                        .textSelection(.enabled)
                                } label: {
                                    HStack {
                                        Text(a.symbol == "GENERAL" ? "Chat" : a.symbol).font(.system(size: 13, weight: .bold, design: .monospaced))
                                        Text(a.question ?? "").font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                                        Spacer()
                                        Text(shortStamp(a.at)).font(.system(size: 10)).foregroundStyle(.secondary)
                                    }
                                }
                                .tint(Color.secondary)
                            }
                        }
                    }
                } else if !store.loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.vertical, 40)
                } else {
                    BDEmpty(text: "Claude hasn't reported yet.")
                }
            }
            .padding(.horizontal, 14).padding(.vertical, 10)
        }
        .background(Color.vantageBg.ignoresSafeArea())
        .navigationTitle("Claude")
        .navigationBarTitleDisplayMode(.inline)
        .vantageRefresh { await store.load() }
        .task { await store.load() }
    }
}

/// Ask Claude about a ticker (fixed symbol on a stock's page, or any ticker on the Claude screen).
struct AskClaudeCard: View {
    @FocusState private var focused: Bool
    let symbol: String?
    @State private var ticker = ""
    @State private var question = ""
    @State private var asking = false
    @State private var answer: String?
    @State private var failed = false

    var body: some View {
        BDCard {
            Text(symbol.map { "ASK CLAUDE ABOUT \($0)" } ?? "ASK CLAUDE").font(.system(size: 10, weight: .heavy)).foregroundStyle(.secondary)
            if symbol == nil {
                TextField("Ticker, e.g. MSFT", text: $ticker).tickerInput().focused($focused)
                    .font(.system(size: 13, design: .monospaced))
                    .padding(8).background(Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
            }
            TextField("Question (optional) — e.g. buy now or wait?", text: $question, axis: .vertical)
                .focused($focused)
                .font(.system(size: 12)).lineLimit(1...3)
                .padding(8).background(Color.white.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
            Button {
                Task { await ask() }
            } label: {
                HStack(spacing: 6) {
                    if asking { ProgressView().controlSize(.small) }
                    Text(asking ? "Claude is researching…" : "Ask").font(.system(size: 13, weight: .semibold))
                }
                .frame(maxWidth: .infinity).padding(.vertical, 8)
                .background(Color.white.opacity(asking ? 0.06 : 0.12), in: RoundedRectangle(cornerRadius: 8))
            }
            .buttonStyle(.plain)
            .disabled(asking || sym.isEmpty)
            if let a = answer {
                claudeText(a).font(.system(size: 12)).foregroundStyle(failed ? Color.vantageRed : .primary)
                    .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            }
        }
        .keyboardDone($focused)
    }

    private var sym: String { (symbol ?? ticker).trimmingCharacters(in: .whitespaces).uppercased() }

    private func ask() async {
        focused = false
        asking = true; answer = nil; failed = false
        let r = await BridgeAsk.run(kind: "ask", symbol: sym, note: question, timeout: 180)
        answer = r.ok ? r.message : r.message
        failed = !r.ok
        asking = false
        await ClaudeStore.shared.load()
    }
}

/// Home-screen Ask Claude: a clean entry into the chat (ClaudeChatViews.swift) — composer with photo attach,
/// suggestion chips, and the latest answer as a short preview.
struct AskAnythingCard: View {
    @ObservedObject private var store = ClaudeStore.shared
    @ObservedObject private var chat = ClaudeChatStore.shared
    @State private var open = false
    private let suggestions = ["What's happening today?", "What needs me now?", "How is my money doing?",
                               "What should I watch this week?"]

    var body: some View {
        let last = chat.turns(store.doc).last
        VStack(alignment: .leading, spacing: 12) {
            Button { open = true } label: {
                HStack(spacing: 8) {
                    Image(systemName: "sparkles").font(.system(size: 13, weight: .semibold)).foregroundStyle(.primary)
                        .frame(width: 26, height: 26).background(Color.white.opacity(0.10), in: Circle())
                    Text("Claude").font(.system(size: 16, weight: .semibold))
                    Spacer()
                    if chat.asking { ProgressView().controlSize(.small) }
                    Text("Open chat").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                    Image(systemName: "chevron.right").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                }
            }
            .buttonStyle(.plain)
            if let t = last {
                Button { open = true } label: {
                    VStack(alignment: .leading, spacing: 6) {
                        Text(t.question).font(.system(size: 13, weight: .semibold)).foregroundStyle(.secondary).lineLimit(1)
                        if let a = t.answer {
                            Text(previewText(a)).font(.system(size: 15)).foregroundStyle(.primary)
                                .lineLimit(4).multilineTextAlignment(.leading).lineSpacing(2)
                        } else {
                            Text("Claude is reading your accounts, the market and the news…")
                                .font(.system(size: 14)).foregroundStyle(.secondary)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.plain)
            } else {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(suggestions, id: \.self) { s in
                            Button { chat.send(s, images: []); open = true } label: {
                                Text(s).font(.system(size: 12)).padding(.horizontal, 11).padding(.vertical, 7)
                                    .background(Color.white.opacity(0.07), in: Capsule())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
            ChatComposer(onSend: { open = true })
                .clipShape(RoundedRectangle(cornerRadius: 16))
        }
        .padding(14)
        .background(Color.vantageCard, in: RoundedRectangle(cornerRadius: 18))
        .overlay(RoundedRectangle(cornerRadius: 18).strokeBorder(Color.vantageBorder))
        .task { if store.doc == nil { await store.load() } }
        #if os(iOS)
        .fullScreenCover(isPresented: $open) { NavigationStack { ClaudeChatView() } }
        #else
        .sheet(isPresented: $open) { NavigationStack { ClaudeChatView() }.frame(minWidth: 620, minHeight: 720) }
        #endif
    }

    /// Plain preview: markdown markers and the "Done in the system" block stripped.
    private func previewText(_ a: String) -> String {
        let main = a.components(separatedBy: "Done in the system:").first ?? a
        return main.replacingOccurrences(of: "**", with: "").replacingOccurrences(of: "\n- ", with: "\n• ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }
}


/// Claude answers come as light markdown (**bold**, lists): render it instead of showing asterisks.
func claudeText(_ s: String) -> Text {
    // "~$1,000" means "about", not strikethrough: escape tildes before parsing
    let src = s.replacingOccurrences(of: "~", with: "\\~")
    if let a = try? AttributedString(markdown: src, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)) {
        return Text(a)
    }
    return Text(s)
}

extension View {
    /// A "Done" button above the keyboard (iPhone) that drops focus.
    func keyboardDone(_ focus: FocusState<Bool>.Binding) -> some View {
        #if os(iOS)
        return self.toolbar {
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { focus.wrappedValue = false }.fontWeight(.semibold)
            }
        }
        #else
        return self
        #endif
    }
}
