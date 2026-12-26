//
//  TradeDetailView.swift
//  Vantage
//

import SwiftUI
import SwiftData

struct TradeDetailView: View {
    @Bindable var trade: Trade
    @Environment(\.modelContext) private var modelContext
    @State private var showSaved = false

    // Editable state (initialized from trade)
    @State private var exitPriceStr = ""
    @State private var commissionStr = ""
    @State private var thesis = ""
    @State private var catalyst = ""
    @State private var notes = ""
    @State private var signalNotes = ""
    @State private var lessonLearned = ""

    var body: some View {
        List {
            pnlHeader
            tradeInfoSection
            pricesSection
            timingSection
            gradeSection
            contextSection
            emotionsSection
            lessonSection
        }
        .navigationTitle(trade.ticker)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .primaryAction) {
                Button {
                    saveChanges()
                } label: {
                    Text(showSaved ? "Saved" : "Save")
                        .fontWeight(.semibold)
                }
                .disabled(showSaved)
            }
        }
        .onAppear { loadEditableFields() }
    }

    // MARK: - Load / Save

    private func loadEditableFields() {
        exitPriceStr = trade.exitPrice > 0 ? String(format: "%.2f", trade.exitPrice) : ""
        commissionStr = String(format: "%.2f", trade.commission)
        thesis = trade.thesis
        catalyst = trade.marketCatalyst
        notes = trade.notes
        signalNotes = trade.signalNotes
        // lessonLearned is stored in notes with a prefix
        if trade.notes.contains("[LESSON]") {
            let parts = trade.notes.components(separatedBy: "[LESSON]")
            notes = parts[0].trimmingCharacters(in: .whitespacesAndNewlines)
            lessonLearned = parts.count > 1 ? parts[1].trimmingCharacters(in: .whitespacesAndNewlines) : ""
        }
    }

    private func saveChanges() {
        // Update prices
        if let exit = Double(exitPriceStr), exit > 0 {
            trade.exitPrice = exit
        }
        trade.commission = Double(commissionStr) ?? 0

        // Recompute P&L if exit price changed
        if trade.exitPrice > 0 {
            trade.computeResults()
        }

        // Update context
        trade.thesis = thesis
        trade.marketCatalyst = catalyst
        trade.signalNotes = signalNotes

        // Combine notes + lesson
        if !lessonLearned.isEmpty {
            trade.notes = notes.isEmpty ? "[LESSON]\(lessonLearned)" : "\(notes)\n[LESSON]\(lessonLearned)"
        } else {
            trade.notes = notes
        }

        // Mark for re-sync
        trade.isSynced = false

        try? modelContext.save()

        withAnimation {
            showSaved = true
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
            showSaved = false
        }
    }

    // MARK: - P&L Header

    private var pnlHeader: some View {
        Section {
            VStack(spacing: 8) {
                if trade.exitPrice > 0 {
                    Text(PnLFormatter.currency(trade.effectivePnl))
                        .font(.system(size: 36, weight: .bold).monospacedDigit())
                        .foregroundStyle(Color.pnlColor(trade.effectivePnl))
                } else {
                    Text("OPEN")
                        .font(.system(size: 28, weight: .bold))
                        .foregroundStyle(.orange)
                }

                HStack(spacing: 12) {
                    badge(trade.direction.label, color: trade.direction == .call || trade.direction == .long ? .green : .red)
                    badge(trade.instrumentType.label, color: .blue)
                    if trade.exitPrice > 0 {
                        badge(trade.effectiveOutcome.label, color: Color.pnlColor(trade.effectivePnl))
                    } else {
                        badge("Open", color: .orange)
                    }
                }
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 8)
        }
    }

    // MARK: - Trade Info

    private var tradeInfoSection: some View {
        Section("Trade") {
            LabeledContent("Ticker", value: trade.ticker)
            LabeledContent("Date", value: trade.tradeDate.formatted(.dateTime.month(.abbreviated).day().year()))

            if trade.instrumentType == .option {
                if let strike = trade.strike {
                    LabeledContent("Strike", value: "$\(String(format: "%.2f", strike))")
                }
                if let expiry = trade.expiry {
                    LabeledContent("Expiry", value: expiry.formatted(.dateTime.month(.abbreviated).day().year()))
                }
            }

            LabeledContent("Size", value: trade.sizeLabel)
        }
    }

    // MARK: - Prices (editable exit)

    private var pricesSection: some View {
        Section("Prices") {
            LabeledContent("Entry", value: "$\(String(format: "%.2f", trade.entryPrice))")

            HStack {
                Text("Exit")
                Spacer()
                HStack(spacing: 2) {
                    Text("$")
                        .foregroundStyle(.secondary)
                    TextField("0.00", text: $exitPriceStr)
                        .keyboardType(.decimalPad)
                        .multilineTextAlignment(.trailing)
                        .frame(width: 80)
                }
            }

            HStack {
                Text("Commission")
                Spacer()
                HStack(spacing: 2) {
                    Text("$")
                        .foregroundStyle(.secondary)
                    TextField("0.00", text: $commissionStr)
                        .keyboardType(.decimalPad)
                        .multilineTextAlignment(.trailing)
                        .frame(width: 80)
                }
            }

            if let pnlPct = trade.pnlPercent {
                LabeledContent("Return", value: PnLFormatter.percent(pnlPct))
                    .foregroundStyle(Color.pnlColor(pnlPct))
            }
        }
    }

    // MARK: - Timing

    private var timingSection: some View {
        Section("Timing") {
            if let entry = trade.entryTime {
                LabeledContent("Entry Time", value: entry.formatted(.dateTime.hour().minute()))
            }
            if let exit = trade.exitTime {
                LabeledContent("Exit Time", value: exit.formatted(.dateTime.hour().minute()))
            }
        }
    }

    // MARK: - Grade

    private var gradeSection: some View {
        Section("Grade") {
            HStack(spacing: 8) {
                ForEach(TradeGrade.allCases) { g in
                    Button {
                        trade.grade = (trade.grade == g) ? nil : g
                        trade.isSynced = false
                    } label: {
                        Text(g.label)
                            .font(.headline)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 8)
                            .background(trade.grade == g ? gradeColor(g).opacity(0.3) : Color.gray.opacity(0.2))
                            .foregroundStyle(trade.grade == g ? gradeColor(g) : .secondary)
                            .clipShape(RoundedRectangle(cornerRadius: 8))
                    }
                    .buttonStyle(.plain)
                }
            }
        }
    }

    // MARK: - Context (editable)

    private var contextSection: some View {
        Section {
            VStack(alignment: .leading, spacing: 4) {
                Text("Thesis").font(.caption).foregroundStyle(.secondary)
                TextField("Why did you take this trade?", text: $thesis, axis: .vertical)
                    .lineLimit(2...5)
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("Catalyst").font(.caption).foregroundStyle(.secondary)
                TextField("Market event, news, earnings...", text: $catalyst, axis: .vertical)
                    .lineLimit(1...3)
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("Signal Source").font(.caption).foregroundStyle(.secondary)
                TextField("Where did the idea come from?", text: $signalNotes, axis: .vertical)
                    .lineLimit(1...3)
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("Notes").font(.caption).foregroundStyle(.secondary)
                TextField("Anything else...", text: $notes, axis: .vertical)
                    .lineLimit(1...5)
            }
        } header: {
            Text("Context")
        } footer: {
            Text("This data trains your personal edge model. The more context you add, the smarter the analyzer gets.")
                .font(.caption2)
        }
    }

    // MARK: - Emotions (editable)

    private var emotionsSection: some View {
        Section("Emotions") {
            HStack {
                Text("Entry")
                Spacer()
                emotionPicker(selection: Binding(
                    get: { trade.emotionEntry },
                    set: { trade.emotionEntry = $0; trade.isSynced = false }
                ))
            }
            HStack {
                Text("Exit")
                Spacer()
                emotionPicker(selection: Binding(
                    get: { trade.emotionExit },
                    set: { trade.emotionExit = $0; trade.isSynced = false }
                ))
            }
        }
    }

    private func emotionPicker(selection: Binding<EmotionType?>) -> some View {
        Menu {
            Button("None") { selection.wrappedValue = nil }
            ForEach(EmotionType.allCases) { emotion in
                Button(emotion.label) { selection.wrappedValue = emotion }
            }
        } label: {
            Text(selection.wrappedValue?.label ?? "Select")
                .foregroundStyle(selection.wrappedValue != nil ? .primary : .secondary)
        }
    }

    // MARK: - Lesson Learned

    private var lessonSection: some View {
        Section {
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Image(systemName: "brain")
                        .foregroundStyle(.purple)
                    Text("What did you learn?")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if trade.effectiveOutcome == .loss {
                    Text("What would you do differently?")
                        .font(.caption2)
                        .foregroundStyle(.orange)
                } else if trade.effectiveOutcome == .win {
                    Text("What worked? Can you repeat this setup?")
                        .font(.caption2)
                        .foregroundStyle(.green)
                }

                TextField("Key takeaway from this trade...", text: $lessonLearned, axis: .vertical)
                    .lineLimit(2...6)
            }
        } header: {
            Text("Lesson")
        } footer: {
            Text("Saved with the notes of this trade.")
                .font(.caption2)
        }
    }

    // MARK: - Grade Color

    private func gradeColor(_ grade: TradeGrade) -> Color {
        switch grade {
        case .a: return .green
        case .b: return .mint
        case .c: return .yellow
        case .d: return .orange
        case .f: return .red
        }
    }

    // MARK: - Badge

    private func badge(_ text: String, color: Color) -> some View {
        Text(text)
            .font(.caption.bold())
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(color.opacity(0.2))
            .foregroundStyle(color)
            .clipShape(RoundedRectangle(cornerRadius: 6))
    }
}
