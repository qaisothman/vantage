//
//  WaitingChangesCard.swift
//  Vantage
//
//  Changes Claude prepared in the chat. Nothing changes until the owner taps OK (server: changes.py).
//

import SwiftUI

struct WaitingChangesCard: View {
    let changes: [BDControls.Change]
    let busy: Set<String>
    let answer: (BDControls.Change, Bool) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 4) {
                Text("WAITING FOR YOUR OK").font(.system(size: 12, weight: .bold)).foregroundStyle(.secondary)
                Text("Prepared by Claude in the chat. Nothing changes until you tap OK.")
                    .font(.system(size: 13)).foregroundStyle(.secondary)
            }
            ForEach(changes) { change in
                if change.id != changes.first?.id { Divider().overlay(Color.white.opacity(0.08)) }
                WaitingChangeRow(change: change, busy: busy.contains(change.id)) { answer(change, $0) }
            }
        }
        .vCard()
    }
}

private struct WaitingChangeRow: View {
    let change: BDControls.Change
    let busy: Bool
    let answer: (Bool) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            VStack(alignment: .leading, spacing: 4) {
                Text(change.text).font(.system(size: 15, weight: .semibold))
                if let why = change.why, !why.isEmpty {
                    Text("Claude's reason: \(why)").font(.system(size: 13)).foregroundStyle(.secondary)
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 10) {
                VSecondaryButton(title: "No") { answer(false) }
                VSecondaryButton(title: "OK") { answer(true) }
            }
            .accessibilityElement(children: .contain)
            .accessibilityLabel(change.text)
            .disabled(busy)
            .opacity(busy ? 0.5 : 1)
        }
    }
}
