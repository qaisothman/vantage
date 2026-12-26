//
//  JournalStore.swift
//  Vantage
//
//  Trade journal across every account. Server doc 'journal' (ibkr_bridge/journal.py): bridge trades from the
//  scorecard + the owner's own IBKR trades paired from recorded fills, each tagged active / income / longterm / paper.
//  The manual log (SwiftData `Trade`) is merged in as account "log".
//  Notes / grade / emotion / tags per trade live in Supabase `journal_notes` (owner-only RLS).
//

import Foundation
import Combine
import Supabase

struct BDJournalAccount: Decodable, Identifiable, Hashable {
    var id: String { key }
    let key: String
    let label: String
    let book: String
    let id_: String?
    enum CodingKeys: String, CodingKey { case key, label, book, id_ = "id" }
}

struct BDJournalTrade: Decodable {
    let id: String
    let account: String
    let source: String
    let symbol: String
    let desc: String
    let kind: String
    let side: String
    let qty: Double?
    let entry: Double?
    let exit: Double?
    let opened: String?
    let closed: String?
    let days: Int?
    let pnl: Double?
    let pnlPct: Double?
    let R: Double?
    let edge: Double?
    let status: String
    let how: String?
    let strategy: String?
    let why: String?
    let fees: Double?
}

struct BDJournal: Decodable {
    let asOf: String?
    let accounts: [BDJournalAccount]
    let trades: [BDJournalTrade]
    let fillsSince: String?
    let note: String?
}

struct JournalNote: Codable, Equatable {
    var trade_key: String
    var note: String?
    var grade: String?
    var emotion: String?
    var tags: [String] = []
    var followed_plan: Bool?
}

/// One row in the journal, whatever its source.
struct JournalEntry: Identifiable, Hashable {
    let id: String
    let account: String          // active | income | longterm | paper | log
    let source: String           // bridge | manual | log
    let symbol: String
    let desc: String
    let kind: String
    let side: String
    let qty: Double?
    let entry: Double?
    let exit: Double?
    let opened: Date?
    let closed: Date?
    let days: Int?
    let pnl: Double
    let pnlPct: Double?
    let R: Double?
    let edge: Double?
    let isOpen: Bool
    let how: String?
    let strategy: String?
    let why: String?
    let fees: Double?
    var logTradeId: UUID? = nil

    /// The day it counts on the calendar: close day (open trades: none).
    var day: Date? { isOpen ? nil : (closed ?? opened) }
    static func == (a: JournalEntry, b: JournalEntry) -> Bool { a.id == b.id }
    func hash(into h: inout Hasher) { h.combine(id) }
}

enum JournalScope: Hashable {
    case total                   // all real money: Active + Income + Long-term + manual log
    case account(String)

    func includes(_ e: JournalEntry) -> Bool {
        switch self {
        case .total: return e.account != "paper"
        case .account(let k): return e.account == k
        }
    }
}

let journalDay: DateFormatter = {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"; f.locale = Locale(identifier: "en_US_POSIX"); return f
}()

@MainActor
final class JournalStore: ObservableObject {
    static let shared = JournalStore()
    @Published private(set) var doc: BDJournal?
    @Published private(set) var updated: Date?
    @Published private(set) var notes: [String: JournalNote] = [:]
    @Published var scope: JournalScope = .total
    private struct Row: Decodable { let doc: BDJournal; let updated_at: String? }

    func load() async {
        let client = SupabaseConfig.client
        let rows: [Row]? = try? await client.from("bridge_docs")
            .select("doc,updated_at").eq("kind", value: "journal").limit(1).execute().value
        if let r = rows?.first { doc = r.doc; updated = r.updated_at.flatMap { parseISO($0) } }
        let ns: [JournalNote]? = try? await client.from("journal_notes")
            .select("trade_key,note,grade,emotion,tags,followed_plan").execute().value
        if let ns { notes = Dictionary(ns.map { ($0.trade_key, $0) }, uniquingKeysWith: { a, _ in a }) }
    }

    func save(_ n: JournalNote) async throws {
        try await SupabaseConfig.client.from("journal_notes").upsert(n, onConflict: "user_id,trade_key").execute()
        notes[n.trade_key] = n
    }

    /// Server trades + the manual log, newest first.
    func entries(log: [Trade]) -> [JournalEntry] {
        var out: [JournalEntry] = (doc?.trades ?? []).map { t in
            JournalEntry(id: t.id, account: t.account, source: t.source, symbol: t.symbol, desc: t.desc, kind: t.kind,
                         side: t.side, qty: t.qty, entry: t.entry, exit: t.exit,
                         opened: t.opened.flatMap { journalDay.date(from: $0) },
                         closed: t.closed.flatMap { journalDay.date(from: $0) }, days: t.days, pnl: t.pnl ?? 0,
                         pnlPct: t.pnlPct, R: t.R, edge: t.edge, isOpen: t.status == "open", how: t.how,
                         strategy: t.strategy, why: t.why, fees: t.fees)
        }
        for t in log {
            let isOpt = t.instrumentType == .option
            let what = isOpt
                ? "\(t.ticker) \(t.strike.map { Fmt.strike($0) } ?? "")\(t.direction == .call ? "C" : "P")" + (t.expiry.map { " " + $0.formatted(.dateTime.day().month(.abbreviated)) } ?? "")
                : t.ticker
            out.append(JournalEntry(id: "log-" + t.id.uuidString, account: "log", source: "log", symbol: t.ticker, desc: what,
                                    kind: isOpt ? "option" : "stock",
                                    side: (t.direction == .short) ? "short" : "long",
                                    qty: Double(t.contracts ?? 0) > 0 ? Double(t.contracts ?? 0) : (t.shares ?? t.quantity),
                                    entry: t.entryPrice, exit: t.exitPrice > 0 ? t.exitPrice : nil,
                                    opened: t.entryTime ?? t.tradeDate, closed: t.exitTime ?? t.tradeDate, days: nil,
                                    pnl: t.effectivePnl, pnlPct: t.pnlPercent, R: nil, edge: nil, isOpen: false,
                                    how: t.outcome.rawValue.capitalized, strategy: t.accountName.isEmpty ? "Old log" : t.accountName,
                                    why: t.thesis.isEmpty ? nil : t.thesis, fees: t.commission > 0 ? t.commission : nil,
                                    logTradeId: t.id))
        }
        return out.sorted { ($0.day ?? .distantFuture) > ($1.day ?? .distantFuture) }
    }

    func label(_ key: String) -> String {
        if key == "log" { return "Old log" }
        return doc?.accounts.first { $0.key == key }?.label ?? key.capitalized
    }
}
