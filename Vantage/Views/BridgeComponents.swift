//
//  BridgeComponents.swift
//  Vantage
//
//  Small shared pieces for the account pages.
//

import SwiftUI

struct BDCard<Content: View>: View {
    var stroke: Color = .vantageBorder
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 12) { content }          // same card as vCard
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.vantageCard)
            .overlay(RoundedRectangle(cornerRadius: 18).strokeBorder(stroke, lineWidth: 1))
            .clipShape(RoundedRectangle(cornerRadius: 18))
    }
}

struct BDStat: View {
    let label: String
    let value: String
    var color: Color = .primary
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label.uppercased()).font(.system(size: 11, weight: .bold)).foregroundStyle(.secondary)
            Text(value).font(.system(size: 17, weight: .bold, design: .rounded))
                .foregroundStyle(color).lineLimit(1).minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct BDBadge: View {
    let text: String
    var color: Color = .vantageGreen
    var body: some View {
        let c: Color = color.isMeaning ? color : .secondary              // colour only when it means something
        Text(text).font(.system(size: 11, weight: .bold))
            .padding(.horizontal, 8).padding(.vertical, 3)
            .background(c.opacity(color.isMeaning ? 0.16 : 0.12)).foregroundStyle(c).clipShape(Capsule())
    }
}

struct BDSectionTitle: View {
    let text: String
    var body: some View {
        Text(text).font(.system(size: 17, weight: .bold)).foregroundStyle(.primary).padding(.top, 10)
    }
}

struct BDEmpty: View {
    let text: String
    var body: some View {
        Text(text).font(.system(size: 13)).foregroundStyle(.secondary)
            .padding(14).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.vantageCard).clipShape(RoundedRectangle(cornerRadius: 12))
            .accessibilityIdentifier("page.empty")
    }
}

/// Real / Paper switch and "Updated 4 min ago", at the top of the account pages.
struct BDFreshness: View {
    let account: BDAccount?
    let updated: Date?
    @ObservedObject private var store = BridgeDocsStore.shared
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Picker("", selection: $store.book) {
                Text(accountText("Real money")).tag("real")
                Text("Paper").tag("paper")
            }
            .pickerStyle(.segmented)
            HStack(spacing: 6) {
                // The switch above already says which book: no REAL chip or raw account ids here
                Spacer()
                if let updated {
                    Text("Updated \(updated.formatted(.relative(presentation: .named)))").font(.system(size: 11)).foregroundStyle(.secondary)
                } else {
                    Text("waiting for the server").font(.system(size: 10)).foregroundStyle(.orange)
                }
            }
        }
    }
}

