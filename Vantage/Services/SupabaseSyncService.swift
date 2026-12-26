//
//  SupabaseSyncService.swift
//  Vantage
//

import Foundation
import SwiftData
import Observation
import Supabase

@Observable
final class SupabaseSyncService {
    static let shared = SupabaseSyncService()

    private let client = SupabaseConfig.client

    // MARK: - Sync State

    var isSyncing = false
    var lastSyncDate: Date?
    var lastError: String?
    var syncedTradesCount = 0
    var syncedPositionsCount = 0

    private var backgroundTask: Task<Void, Never>?

    // MARK: - Auth

    var isAuthenticated: Bool = false
    var currentUserId: UUID?

    func refreshAuthState() async {
        let session = try? await client.auth.session
        isAuthenticated = session != nil
        currentUserId = session?.user.id
    }

    // MARK: - Full Sync

    @ObservationIgnored private var lastPull = Date.distantPast

    func sync(modelContext: ModelContext, pullAll: Bool = true) async {
        guard !vantageSimulation else { return }          // the old manual log has no server side in the simulation
        await refreshAuthState()
        guard isAuthenticated else {
            lastError = "Not signed in"
            return
        }

        isSyncing = true
        lastError = nil

        do {
            try await pushTrades(modelContext: modelContext)
            try await pushPositions(modelContext: modelContext)
            try await pushSnapshots(modelContext: modelContext)
            try await pushDailyStats(modelContext: modelContext)
            // The manual log rarely changes, so it isn't pulled on every 5 min sync:
            // pull on launch / manual sync, and every 6 h in the background.
            if pullAll || Date().timeIntervalSince(lastPull) > 6 * 3600 {
                try await pullTrades(modelContext: modelContext)
                try await pullPositions(modelContext: modelContext)
                lastPull = Date()
            }
            try modelContext.save()
            lastSyncDate = Date()
        } catch {
            lastError = error.localizedDescription
        }

        isSyncing = false
    }

    // MARK: - Background Sync (every 5 min)

    func startBackgroundSync(modelContext: ModelContext) {
        stopBackgroundSync()
        backgroundTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.sync(modelContext: modelContext, pullAll: false)
                try? await Task.sleep(for: .seconds(300))
            }
        }
    }

    func stopBackgroundSync() {
        backgroundTask?.cancel()
        backgroundTask = nil
    }

    // MARK: - Push Trades

    private func pushTrades(modelContext: ModelContext) async throws {
        let descriptor = FetchDescriptor<Trade>(predicate: #Predicate { !$0.isSynced })
        let unsynced = try modelContext.fetch(descriptor)
        guard let userId = currentUserId else { return }

        for trade in unsynced {
            let dto = TradeDTO(from: trade, userId: userId)

            if let supabaseId = trade.supabaseId {
                try await client.from("trades")
                    .update(dto)
                    .eq("id", value: supabaseId)
                    .execute()
            } else {
                let response: [IDRow] = try await client.from("trades")
                    .insert(dto)
                    .select("id")
                    .execute()
                    .value

                if let row = response.first {
                    trade.supabaseId = row.id
                }
            }

            trade.isSynced = true
            syncedTradesCount += 1
            // Save immediately so supabaseId persists even if sync is interrupted
            try modelContext.save()
        }
    }

    // MARK: - Push Positions

    private func pushPositions(modelContext: ModelContext) async throws {
        let descriptor = FetchDescriptor<Position>(predicate: #Predicate { !$0.isSynced })
        let unsynced = try modelContext.fetch(descriptor)
        guard let userId = currentUserId else { return }

        for position in unsynced {
            let dto = PositionDTO(from: position, userId: userId)

            if let supabaseId = position.supabaseId {
                try await client.from("positions")
                    .update(dto)
                    .eq("id", value: supabaseId)
                    .execute()
            } else {
                let response: [IDRow] = try await client.from("positions")
                    .insert(dto)
                    .select("id")
                    .execute()
                    .value

                if let row = response.first {
                    position.supabaseId = row.id
                }
            }

            position.isSynced = true
            syncedPositionsCount += 1
            try modelContext.save()
        }
    }

    // MARK: - Push Snapshots

    private func pushSnapshots(modelContext: ModelContext) async throws {
        let descriptor = FetchDescriptor<PortfolioSnapshot>(predicate: #Predicate { !$0.isSynced })
        let unsynced = try modelContext.fetch(descriptor)
        guard let userId = currentUserId else { return }

        for snapshot in unsynced {
            let dto = SnapshotDTO(from: snapshot, userId: userId)

            if let supabaseId = snapshot.supabaseId {
                try await client.from("portfolio_snapshots")
                    .update(dto)
                    .eq("id", value: supabaseId)
                    .execute()
            } else {
                let response: [IDRow] = try await client.from("portfolio_snapshots")
                    .insert(dto)
                    .select("id")
                    .execute()
                    .value

                if let row = response.first {
                    snapshot.supabaseId = row.id
                }
            }

            snapshot.isSynced = true
            try modelContext.save()
        }
    }

    // MARK: - Push Daily Stats

    private func pushDailyStats(modelContext: ModelContext) async throws {
        let descriptor = FetchDescriptor<DailyStats>(predicate: #Predicate { !$0.isSynced })
        let unsynced = try modelContext.fetch(descriptor)
        guard let userId = currentUserId else { return }

        for stat in unsynced {
            let dto = DailyStatsDTO(from: stat, userId: userId)

            if let supabaseId = stat.supabaseId {
                try await client.from("daily_stats")
                    .update(dto)
                    .eq("id", value: supabaseId)
                    .execute()
            } else {
                let response: [IDRow] = try await client.from("daily_stats")
                    .insert(dto)
                    .select("id")
                    .execute()
                    .value

                if let row = response.first {
                    stat.supabaseId = row.id
                }
            }

            stat.isSynced = true
            try modelContext.save()
        }
    }

    // MARK: - Pull Trades

    private func pullTrades(modelContext: ModelContext) async throws {
        let remote: [TradeDTO] = try await client.from("trades")
            .select()
            .order("trade_date", ascending: false)
            .execute()
            .value

        let allTrades = try modelContext.fetch(FetchDescriptor<Trade>())
        let existingIds = Set(allTrades.compactMap(\.supabaseId))
        // Secondary dedup: match by ticker + entry time to catch orphaned locals
        let existingFingerprints = Set(allTrades.map { "\($0.ticker)|\($0.entryTime?.timeIntervalSince1970 ?? 0)" })

        for dto in remote {
            guard let remoteId = dto.id, !existingIds.contains(remoteId) else { continue }
            // Check fingerprint to avoid duplicates when supabaseId was lost
            let remoteEntryTs = dto.entryTime.flatMap { DateFormatters.iso.date(from: $0) }?.timeIntervalSince1970 ?? 0
            let fingerprint = "\(dto.ticker)|\(remoteEntryTs)"
            if existingFingerprints.contains(fingerprint) {
                // Link the existing local trade to this remote ID instead of creating a duplicate
                if let match = allTrades.first(where: { $0.supabaseId == nil && "\($0.ticker)|\($0.entryTime?.timeIntervalSince1970 ?? 0)" == fingerprint }) {
                    match.supabaseId = remoteId
                    match.isSynced = true
                }
                continue
            }
            let trade = dto.toSwiftData()
            modelContext.insert(trade)
        }
    }

    // MARK: - Pull Positions

    private func pullPositions(modelContext: ModelContext) async throws {
        let remote: [PositionDTO] = try await client.from("positions")
            .select()
            .order("entry_date", ascending: false)
            .execute()
            .value

        let allPositions = try modelContext.fetch(FetchDescriptor<Position>())

        // The broker sync refreshes the remote table by delete +
        // re-insert, so row ids change on EVERY sync. Matching on supabaseId would
        // delete and recreate every local position each cycle and destroy
        // user-entered thesis/target/stop/notes and the entry date.
        // Match on the position's IDENTITY and merge market data in.
        func identity(_ t: String, _ it: String, _ dir: String, _ strike: Double?, _ expiry: String?) -> String {
            "\(t)|\(it)|\(dir)|\(strike.map { String(format: "%.2f", $0) } ?? "-")|\(expiry.map { String($0.prefix(10)) } ?? "-")"
        }

        var localByKey: [String: Position] = [:]
        for p in allPositions where p.status == "open" {
            localByKey[identity(p.ticker, p.instrumentType.rawValue, p.direction.rawValue, p.strike, p.expiry?.isoDateString)] = p
        }

        var remoteKeys = Set<String>()
        for dto in remote {
            let k = identity(dto.ticker, dto.instrumentType, dto.direction, dto.strike, dto.expiry)
            remoteKeys.insert(k)
            if let existing = localByKey[k] {
                // MERGE: refresh market data + id; preserve user fields and entry date
                existing.supabaseId = dto.id
                existing.isSynced = true
                existing.entryPrice = dto.entryPrice          // broker weighted-average cost
                existing.quantity = dto.quantity ?? existing.quantity
                existing.shares = dto.shares ?? existing.shares
                existing.contracts = dto.contracts ?? existing.contracts
                existing.currentPrice = dto.currentPrice ?? existing.currentPrice
                existing.lastUpdated = Date()
                if let sp = dto.stopPrice { existing.stopPrice = sp }   // broker stop wins when present
            } else {
                let position = dto.toSwiftData()
                modelContext.insert(position)
            }
        }

        // Remove synced positions that no longer exist at the broker.
        // Local-only rows (supabaseId == nil) are pending push — keep them.
        for p in allPositions where p.status == "open" {
            let k = identity(p.ticker, p.instrumentType.rawValue, p.direction.rawValue, p.strike, p.expiry?.isoDateString)
            if p.supabaseId != nil && !remoteKeys.contains(k) {
                modelContext.delete(p)
            }
        }
    }
}

// MARK: - DTOs (Codable structs for Supabase transport)

private struct IDRow: Decodable {
    let id: String
}

struct TradeDTO: Codable {
    var id: String?
    var userId: UUID?
    var tradeDate: String
    var instrumentType: String
    var ticker: String
    var direction: String
    var entryPrice: Double
    var exitPrice: Double
    var commission: Double
    var entryTime: String?
    var exitTime: String?
    var strike: Double?
    var expiry: String?
    var contracts: Int?
    var shares: Double?
    var quantity: Double?
    var pnl: Double?
    var pnlPercent: Double?
    var outcome: String?
    var marketCatalyst: String?
    var thesis: String?
    var notes: String?
    var emotionEntry: String?
    var emotionExit: String?
    var grade: String?
    var spyPriceEntry: Double?
    var qqqPriceEntry: Double?
    var vixEntry: Double?
    var signalNotes: String?

    enum CodingKeys: String, CodingKey {
        case id
        case userId = "user_id"
        case tradeDate = "trade_date"
        case instrumentType = "instrument_type"
        case ticker, direction
        case entryPrice = "entry_price"
        case exitPrice = "exit_price"
        case commission
        case entryTime = "entry_time"
        case exitTime = "exit_time"
        case strike, expiry, contracts, shares, quantity
        case pnl
        case pnlPercent = "pnl_percent"
        case outcome
        case marketCatalyst = "market_catalyst"
        case thesis, notes
        case emotionEntry = "emotion_entry"
        case emotionExit = "emotion_exit"
        case grade
        case spyPriceEntry = "spy_price_entry"
        case qqqPriceEntry = "qqq_price_entry"
        case vixEntry = "vix_entry"
        case signalNotes = "signal_notes"
    }

    init(from trade: Trade, userId: UUID) {
        self.userId = userId
        self.tradeDate = trade.tradeDate.isoDateString
        self.instrumentType = trade.instrumentType.rawValue
        self.ticker = trade.ticker
        self.direction = trade.direction.rawValue
        self.entryPrice = trade.entryPrice
        self.exitPrice = trade.exitPrice
        self.commission = trade.commission
        self.entryTime = trade.entryTime?.isoString
        self.exitTime = trade.exitTime?.isoString
        self.strike = trade.strike
        self.expiry = trade.expiry?.isoDateString
        self.contracts = trade.contracts
        self.shares = trade.shares
        self.quantity = trade.quantity
        self.pnl = trade.pnl
        self.pnlPercent = trade.pnlPercent
        self.outcome = trade.outcome.rawValue
        self.marketCatalyst = trade.marketCatalyst.isEmpty ? nil : trade.marketCatalyst
        self.thesis = trade.thesis.isEmpty ? nil : trade.thesis
        self.notes = trade.notes.isEmpty ? nil : trade.notes
        self.emotionEntry = trade.emotionEntry?.rawValue
        self.emotionExit = trade.emotionExit?.rawValue
        self.grade = trade.grade?.rawValue
        self.spyPriceEntry = trade.spyPriceEntry
        self.qqqPriceEntry = trade.qqqPriceEntry
        self.vixEntry = trade.vixEntry
        self.signalNotes = trade.signalNotes.isEmpty ? nil : trade.signalNotes
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decodeIfPresent(String.self, forKey: .id)
        userId = try c.decodeIfPresent(UUID.self, forKey: .userId)
        tradeDate = try c.decode(String.self, forKey: .tradeDate)
        instrumentType = try c.decode(String.self, forKey: .instrumentType)
        ticker = try c.decode(String.self, forKey: .ticker)
        direction = try c.decode(String.self, forKey: .direction)
        entryPrice = try c.decode(Double.self, forKey: .entryPrice)
        exitPrice = try c.decode(Double.self, forKey: .exitPrice)
        commission = try c.decodeIfPresent(Double.self, forKey: .commission) ?? 0
        entryTime = try c.decodeIfPresent(String.self, forKey: .entryTime)
        exitTime = try c.decodeIfPresent(String.self, forKey: .exitTime)
        strike = try c.decodeIfPresent(Double.self, forKey: .strike)
        expiry = try c.decodeIfPresent(String.self, forKey: .expiry)
        contracts = try c.decodeIfPresent(Int.self, forKey: .contracts)
        shares = try c.decodeIfPresent(Double.self, forKey: .shares)
        quantity = try c.decodeIfPresent(Double.self, forKey: .quantity)
        pnl = try c.decodeIfPresent(Double.self, forKey: .pnl)
        pnlPercent = try c.decodeIfPresent(Double.self, forKey: .pnlPercent)
        outcome = try c.decodeIfPresent(String.self, forKey: .outcome)
        marketCatalyst = try c.decodeIfPresent(String.self, forKey: .marketCatalyst)
        thesis = try c.decodeIfPresent(String.self, forKey: .thesis)
        notes = try c.decodeIfPresent(String.self, forKey: .notes)
        emotionEntry = try c.decodeIfPresent(String.self, forKey: .emotionEntry)
        emotionExit = try c.decodeIfPresent(String.self, forKey: .emotionExit)
        grade = try c.decodeIfPresent(String.self, forKey: .grade)
        spyPriceEntry = try c.decodeIfPresent(Double.self, forKey: .spyPriceEntry)
        qqqPriceEntry = try c.decodeIfPresent(Double.self, forKey: .qqqPriceEntry)
        vixEntry = try c.decodeIfPresent(Double.self, forKey: .vixEntry)
        signalNotes = try c.decodeIfPresent(String.self, forKey: .signalNotes)
    }

    func toSwiftData() -> Trade {
        let trade = Trade()
        trade.supabaseId = id
        trade.isSynced = true
        trade.tradeDate = DateFormatters.date.date(from: tradeDate) ?? Date()
        trade.instrumentType = InstrumentType(rawValue: instrumentType) ?? .option
        trade.ticker = ticker
        trade.direction = TradeDirection(rawValue: direction) ?? .call
        trade.entryPrice = entryPrice
        trade.exitPrice = exitPrice
        trade.commission = commission
        trade.entryTime = entryTime.flatMap { DateFormatters.iso.date(from: $0) }
        trade.exitTime = exitTime.flatMap { DateFormatters.iso.date(from: $0) }
        trade.strike = strike
        trade.expiry = expiry.flatMap { DateFormatters.date.date(from: $0) }
        trade.contracts = contracts
        trade.shares = shares
        trade.quantity = quantity
        trade.pnl = pnl
        trade.pnlPercent = pnlPercent
        trade.outcome = TradeOutcome(rawValue: outcome ?? "WIN") ?? .win
        trade.marketCatalyst = marketCatalyst ?? ""
        trade.thesis = thesis ?? ""
        trade.notes = notes ?? ""
        trade.emotionEntry = emotionEntry.flatMap { EmotionType(rawValue: $0) }
        trade.emotionExit = emotionExit.flatMap { EmotionType(rawValue: $0) }
        trade.grade = grade.flatMap { TradeGrade(rawValue: $0) }
        trade.spyPriceEntry = spyPriceEntry
        trade.qqqPriceEntry = qqqPriceEntry
        trade.vixEntry = vixEntry
        trade.signalNotes = signalNotes ?? ""

        // Ensure P&L is computed if not set from remote
        if trade.pnl == nil && trade.exitPrice > 0 {
            trade.computeResults()
        }

        return trade
    }
}

struct PositionDTO: Codable {
    var id: String?
    var userId: UUID?
    var instrumentType: String
    var ticker: String
    var direction: String
    var entryPrice: Double
    var entryDate: String
    var commission: Double
    var strike: Double?
    var expiry: String?
    var contracts: Int?
    var shares: Double?
    var quantity: Double?
    var currentPrice: Double?
    var lastUpdated: String?
    var unrealizedPnl: Double?
    var unrealizedPnlPercent: Double?
    var thesis: String?
    var targetPrice: Double?
    var stopPrice: Double?
    var notes: String?
    var status: String
    var closedAt: String?
    var spyPriceEntry: Double?
    var qqqPriceEntry: Double?
    var vixEntry: Double?

    enum CodingKeys: String, CodingKey {
        case id
        case userId = "user_id"
        case instrumentType = "instrument_type"
        case ticker, direction
        case entryPrice = "entry_price"
        case entryDate = "entry_date"
        case commission, strike, expiry, contracts, shares, quantity
        case currentPrice = "current_price"
        case lastUpdated = "last_updated"
        case unrealizedPnl = "unrealized_pnl"
        case unrealizedPnlPercent = "unrealized_pnl_percent"
        case thesis
        case targetPrice = "target_price"
        case stopPrice = "stop_price"
        case notes, status
        case closedAt = "closed_at"
        case spyPriceEntry = "spy_price_entry"
        case qqqPriceEntry = "qqq_price_entry"
        case vixEntry = "vix_entry"
    }

    init(from position: Position, userId: UUID) {
        self.userId = userId
        self.instrumentType = position.instrumentType.rawValue
        self.ticker = position.ticker
        self.direction = position.direction.rawValue
        self.entryPrice = position.entryPrice
        self.entryDate = position.entryDate.isoString
        self.commission = position.commission
        self.strike = position.strike
        self.expiry = position.expiry?.isoDateString
        self.contracts = position.contracts
        self.shares = position.shares
        self.quantity = position.quantity
        self.currentPrice = position.currentPrice
        self.lastUpdated = position.lastUpdated?.isoString
        self.unrealizedPnl = position.unrealizedPnl
        self.unrealizedPnlPercent = position.unrealizedPnlPercent
        self.thesis = position.thesis.isEmpty ? nil : position.thesis
        self.targetPrice = position.targetPrice
        self.stopPrice = position.stopPrice
        self.notes = position.notes.isEmpty ? nil : position.notes
        self.status = position.status
        self.closedAt = position.closedAt?.isoString
        self.spyPriceEntry = position.spyPriceEntry
        self.qqqPriceEntry = position.qqqPriceEntry
        self.vixEntry = position.vixEntry
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decodeIfPresent(String.self, forKey: .id)
        userId = try c.decodeIfPresent(UUID.self, forKey: .userId)
        instrumentType = try c.decode(String.self, forKey: .instrumentType)
        ticker = try c.decode(String.self, forKey: .ticker)
        direction = try c.decode(String.self, forKey: .direction)
        entryPrice = try c.decode(Double.self, forKey: .entryPrice)
        entryDate = try c.decode(String.self, forKey: .entryDate)
        commission = try c.decodeIfPresent(Double.self, forKey: .commission) ?? 0
        strike = try c.decodeIfPresent(Double.self, forKey: .strike)
        expiry = try c.decodeIfPresent(String.self, forKey: .expiry)
        contracts = try c.decodeIfPresent(Int.self, forKey: .contracts)
        shares = try c.decodeIfPresent(Double.self, forKey: .shares)
        quantity = try c.decodeIfPresent(Double.self, forKey: .quantity)
        currentPrice = try c.decodeIfPresent(Double.self, forKey: .currentPrice)
        lastUpdated = try c.decodeIfPresent(String.self, forKey: .lastUpdated)
        unrealizedPnl = try c.decodeIfPresent(Double.self, forKey: .unrealizedPnl)
        unrealizedPnlPercent = try c.decodeIfPresent(Double.self, forKey: .unrealizedPnlPercent)
        thesis = try c.decodeIfPresent(String.self, forKey: .thesis)
        targetPrice = try c.decodeIfPresent(Double.self, forKey: .targetPrice)
        stopPrice = try c.decodeIfPresent(Double.self, forKey: .stopPrice)
        notes = try c.decodeIfPresent(String.self, forKey: .notes)
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "open"
        closedAt = try c.decodeIfPresent(String.self, forKey: .closedAt)
        spyPriceEntry = try c.decodeIfPresent(Double.self, forKey: .spyPriceEntry)
        qqqPriceEntry = try c.decodeIfPresent(Double.self, forKey: .qqqPriceEntry)
        vixEntry = try c.decodeIfPresent(Double.self, forKey: .vixEntry)
    }

    func toSwiftData() -> Position {
        let pos = Position()
        pos.supabaseId = id
        pos.isSynced = true
        pos.instrumentType = InstrumentType(rawValue: instrumentType) ?? .option
        pos.ticker = ticker
        pos.direction = TradeDirection(rawValue: direction) ?? .call
        pos.entryPrice = entryPrice
        pos.entryDate = DateFormatters.iso.date(from: entryDate) ?? Date()
        pos.commission = commission
        pos.strike = strike
        pos.expiry = expiry.flatMap { DateFormatters.date.date(from: $0) }
        pos.contracts = contracts
        pos.shares = shares
        pos.quantity = quantity
        pos.currentPrice = currentPrice
        pos.lastUpdated = lastUpdated.flatMap { DateFormatters.iso.date(from: $0) }
        pos.thesis = thesis ?? ""
        pos.targetPrice = targetPrice
        pos.stopPrice = stopPrice
        pos.notes = notes ?? ""
        pos.status = status
        pos.closedAt = closedAt.flatMap { DateFormatters.iso.date(from: $0) }
        pos.spyPriceEntry = spyPriceEntry
        pos.qqqPriceEntry = qqqPriceEntry
        pos.vixEntry = vixEntry
        return pos
    }
}

struct SnapshotDTO: Encodable {
    var id: String?
    var userId: UUID?
    var snapshotDate: String
    var totalValue: Double
    var cashBalance: Double
    var investedValue: Double
    var dailyPnl: Double
    var totalRealizedPnl: Double
    var totalUnrealizedPnl: Double

    enum CodingKeys: String, CodingKey {
        case id
        case userId = "user_id"
        case snapshotDate = "snapshot_date"
        case totalValue = "total_value"
        case cashBalance = "cash_balance"
        case investedValue = "invested_value"
        case dailyPnl = "daily_pnl"
        case totalRealizedPnl = "total_realized_pnl"
        case totalUnrealizedPnl = "total_unrealized_pnl"
    }

    init(from snapshot: PortfolioSnapshot, userId: UUID) {
        self.userId = userId
        self.snapshotDate = snapshot.snapshotDate.isoDateString
        self.totalValue = snapshot.totalValue
        self.cashBalance = snapshot.cashBalance
        self.investedValue = snapshot.investedValue
        self.dailyPnl = snapshot.dailyPnl
        self.totalRealizedPnl = snapshot.totalRealizedPnl
        self.totalUnrealizedPnl = snapshot.totalUnrealizedPnl
    }
}

struct DailyStatsDTO: Encodable {
    var id: String?
    var userId: UUID?
    var statDate: String
    var totalPnl: Double
    var tradeCount: Int
    var winCount: Int
    var lossCount: Int
    var winRate: Double

    enum CodingKeys: String, CodingKey {
        case id
        case userId = "user_id"
        case statDate = "stat_date"
        case totalPnl = "total_pnl"
        case tradeCount = "trade_count"
        case winCount = "win_count"
        case lossCount = "loss_count"
        case winRate = "win_rate"
    }

    init(from stat: DailyStats, userId: UUID) {
        self.userId = userId
        self.statDate = stat.statDate.isoDateString
        self.totalPnl = stat.totalPnl
        self.tradeCount = stat.tradeCount
        self.winCount = stat.winCount
        self.lossCount = stat.lossCount
        self.winRate = stat.winRate
    }
}

// MARK: - Date Formatters & Helpers

enum DateFormatters {
    /// Fractional-seconds variant (Supabase usually sends these)
    private static let isoFrac: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()
    /// Whole-second variant: timestamps that land exactly on a second serialize
    /// WITHOUT a fractional part and don't parse with the fractional formatter;
    /// falling back to Date() would corrupt entry dates.
    private static let isoPlain: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    /// Tolerant ISO wrapper: keeps the `.string(from:)`/`.date(from:)` shape
    /// callers expect, tries both variants + the Postgres space-separated form.
    struct TolerantISO {
        func string(from date: Date) -> String { DateFormatters.isoFrac.string(from: date) }
        func date(from s: String) -> Date? {
            if let d = DateFormatters.isoFrac.date(from: s) { return d }
            if let d = DateFormatters.isoPlain.date(from: s) { return d }
            // Postgres "2026-07-24 14:31:00.123+00" fallback
            return DateFormatters.pg.date(from: s) ?? DateFormatters.pgPlain.date(from: s)
        }
    }
    static let iso = TolerantISO()

    private static let pg: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd HH:mm:ss.SSSSSSxxx"
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()
    private static let pgPlain: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd HH:mm:ssxxx"
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()

    static let date: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()
}

extension Date {
    var isoString: String {
        DateFormatters.iso.string(from: self)
    }

    var isoDateString: String {
        DateFormatters.date.string(from: self)
    }
}
