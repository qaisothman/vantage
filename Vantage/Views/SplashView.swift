//
//  SplashView.swift
//  Vantage
//

import SwiftUI

struct SplashView: View {
    @State private var iconScale: CGFloat = 0.6
    @State private var iconOpacity: Double = 0
    @State private var textOpacity: Double = 0
    @State private var glowOpacity: Double = 0
    @State private var lineWidth: CGFloat = 0

    var body: some View {
        ZStack {
            // Background
            Color.vantageBg
                .ignoresSafeArea()

            // Pulsing green glow
            RadialGradient(
                colors: [
                    Color.green.opacity(0.12 * glowOpacity),
                    Color.green.opacity(0.04 * glowOpacity),
                    Color.clear
                ],
                center: .center,
                startRadius: 20,
                endRadius: 200
            )
            .ignoresSafeArea()

            // Horizontal scan line
            Rectangle()
                .fill(
                    LinearGradient(
                        colors: [.clear, .green.opacity(0.15), .clear],
                        startPoint: .leading,
                        endPoint: .trailing
                    )
                )
                .frame(width: lineWidth, height: 1)
                .opacity(glowOpacity)

            VStack(spacing: 20) {
                // Chart icon - same as login
                ZStack {
                    Circle()
                        .fill(.green.opacity(0.08 * glowOpacity))
                        .frame(width: 100, height: 100)

                    Canvas { context, size in
                        let w = size.width
                        let h = size.height

                        let points: [CGPoint] = [
                            CGPoint(x: w * 0.12, y: h * 0.65),
                            CGPoint(x: w * 0.35, y: h * 0.45),
                            CGPoint(x: w * 0.55, y: h * 0.55),
                            CGPoint(x: w * 0.88, y: h * 0.2),
                        ]

                        var glowPath = Path()
                        glowPath.move(to: points[0])
                        for p in points.dropFirst() { glowPath.addLine(to: p) }
                        context.stroke(glowPath, with: .color(.green.opacity(0.3)), lineWidth: 10)

                        var linePath = Path()
                        linePath.move(to: points[0])
                        for p in points.dropFirst() { linePath.addLine(to: p) }
                        context.stroke(linePath, with: .color(.green), lineWidth: 3.5)

                        let last = points.last!
                        context.fill(
                            Path(ellipseIn: CGRect(x: last.x - 5, y: last.y - 5, width: 10, height: 10)),
                            with: .color(.white)
                        )
                    }
                    .frame(width: 56, height: 56)
                }
                .scaleEffect(iconScale)
                .opacity(iconOpacity)

                VStack(spacing: 6) {
                    Text("Vantage")
                        .font(.system(size: 34, weight: .bold))
                        .foregroundStyle(.white)

                    Text("Trading Journal")
                        .font(.system(size: 13, weight: .regular))
                        .foregroundStyle(.white.opacity(0.35))
                        .tracking(2)
                }
                .opacity(textOpacity)
            }
        }
        .onAppear {
            withAnimation(.spring(response: 0.6, dampingFraction: 0.7)) {
                iconScale = 1.0
                iconOpacity = 1.0
            }
            withAnimation(.easeOut(duration: 0.5).delay(0.2)) {
                textOpacity = 1.0
            }
            withAnimation(.easeInOut(duration: 0.8).delay(0.1)) {
                glowOpacity = 1.0
                lineWidth = 300
            }
        }
    }
}
