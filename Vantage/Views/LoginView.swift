//
//  LoginView.swift
//  Vantage
//

import SwiftUI

// MARK: - Animated Background Chart

private struct AnimatedChartBackground: View {
    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0)) { timeline in
            ChartCanvas(time: timeline.date.timeIntervalSinceReferenceDate)
        }
    }
}

private struct ChartCanvas: View {
    let time: Double

    var body: some View {
        Canvas { context, size in
            drawWaves(context: context, size: size)
        }
    }

    private func drawWaves(context: GraphicsContext, size: CGSize) {
        let w = size.width
        let h = size.height

        for lineIndex in 0..<4 {
            let baseY = h * (0.3 + Double(lineIndex) * 0.12)
            let amplitude = h * (0.03 + Double(lineIndex) * 0.008)
            let speed = 0.3 + Double(lineIndex) * 0.15
            let opacity = 0.06 - Double(lineIndex) * 0.012

            let path = buildWavePath(w: w, baseY: baseY, amplitude: amplitude, speed: speed)

            context.stroke(path, with: .color(.green.opacity(opacity)), lineWidth: 1.5)

            var fillPath = path
            fillPath.addLine(to: CGPoint(x: w, y: h))
            fillPath.addLine(to: CGPoint(x: 0, y: h))
            fillPath.closeSubpath()

            let gradient = Gradient(colors: [.green.opacity(opacity * 0.4), .clear])
            context.fill(
                fillPath,
                with: .linearGradient(gradient, startPoint: CGPoint(x: w / 2, y: baseY), endPoint: CGPoint(x: w / 2, y: h))
            )
        }
    }

    private func buildWavePath(w: CGFloat, baseY: CGFloat, amplitude: CGFloat, speed: Double) -> Path {
        var path = Path()
        for x in stride(from: CGFloat(0), through: w, by: 2) {
            let progress = x / w
            let y = baseY
                + sin(progress * .pi * 3 + time * speed) * amplitude
                + cos(progress * .pi * 1.5 + time * speed * 0.7) * amplitude * 0.5
            if x == 0 {
                path.move(to: CGPoint(x: x, y: y))
            } else {
                path.addLine(to: CGPoint(x: x, y: y))
            }
        }
        return path
    }
}

// MARK: - Floating Candlesticks

private struct FloatingCandles: View {
    var body: some View {
        Canvas { context, size in
            let candles: [(x: CGFloat, open: CGFloat, close: CGFloat, high: CGFloat, low: CGFloat)] = [
                (0.08, 0.45, 0.38, 0.35, 0.48),
                (0.16, 0.40, 0.32, 0.30, 0.43),
                (0.24, 0.35, 0.40, 0.30, 0.42),
                (0.32, 0.38, 0.30, 0.27, 0.40),
                (0.40, 0.32, 0.25, 0.22, 0.34),
                (0.48, 0.27, 0.30, 0.24, 0.33),
                (0.56, 0.28, 0.22, 0.19, 0.30),
                (0.64, 0.24, 0.18, 0.15, 0.26),
                (0.72, 0.20, 0.15, 0.12, 0.22),
                (0.80, 0.17, 0.12, 0.09, 0.19),
                (0.88, 0.14, 0.10, 0.07, 0.16),
            ]

            let w = size.width
            let h = size.height
            let candleW: CGFloat = w * 0.035

            for c in candles {
                let x = c.x * w
                let isGreen = c.close < c.open
                let color: Color = isGreen ? .green : .red
                let opacity: Double = 0.08

                let bodyTop = min(c.open, c.close) * h
                let bodyBot = max(c.open, c.close) * h
                let wickTop = c.high * h
                let wickBot = c.low * h

                // Wick
                let wickRect = CGRect(
                    x: x + candleW / 2 - 0.5,
                    y: wickTop,
                    width: 1,
                    height: wickBot - wickTop
                )
                context.fill(Path(wickRect), with: .color(color.opacity(opacity)))

                // Body
                let bodyRect = CGRect(
                    x: x,
                    y: bodyTop,
                    width: candleW,
                    height: max(bodyBot - bodyTop, 2)
                )
                context.fill(
                    Path(roundedRect: bodyRect, cornerRadius: 2),
                    with: .color(color.opacity(opacity))
                )
            }
        }
    }
}

// MARK: - Modern Text Field

private struct VantageTextField: View {
    let icon: String
    let placeholder: String
    @Binding var text: String
    var isSecure: Bool = false

    @FocusState private var isFocused: Bool

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: icon)
                .font(.system(size: 16, weight: .medium))
                .foregroundStyle(isFocused ? .green : .white.opacity(0.35))
                .frame(width: 20)

            if isSecure {
                SecureField("", text: $text, prompt: Text(placeholder).foregroundStyle(.white.opacity(0.25)))
                    .textContentType(.password)
                    .focused($isFocused)
            } else {
                TextField("", text: $text, prompt: Text(placeholder).foregroundStyle(.white.opacity(0.25)))
                    .textContentType(.emailAddress)
                    .autocorrectionDisabled()
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    .keyboardType(.emailAddress)
                    #endif
                    .focused($isFocused)
            }
        }
        .font(.body)
        .foregroundStyle(.white)
        .padding(.horizontal, 18)
        .padding(.vertical, 16)
        .background(
            RoundedRectangle(cornerRadius: 14)
                .fill(.white.opacity(isFocused ? 0.08 : 0.04))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 14)
                .strokeBorder(
                    isFocused
                        ? Color.green.opacity(0.5)
                        : Color.white.opacity(0.06),
                    lineWidth: 1
                )
        )
        .animation(.easeInOut(duration: 0.2), value: isFocused)
    }
}

// MARK: - Login View

struct LoginView: View {
    @EnvironmentObject var authVM: AuthViewModel
    @State private var email = ""
    @State private var password = ""
    @State private var appeared = false

    var body: some View {
        GeometryReader { geo in
            ZStack {
                // Layer 1: Deep dark background
                Color(red: 0.03, green: 0.03, blue: 0.06)
                    .ignoresSafeArea()

                // Layer 2: Floating candles (very subtle)
                FloatingCandles()
                    .ignoresSafeArea()

                // Layer 3: Animated wave lines
                AnimatedChartBackground()
                    .ignoresSafeArea()

                // Layer 4: Top gradient overlay for depth
                VStack {
                    LinearGradient(
                        colors: [
                            Color(red: 0.03, green: 0.03, blue: 0.06),
                            Color(red: 0.03, green: 0.03, blue: 0.06).opacity(0.8),
                            .clear
                        ],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                    .frame(height: geo.size.height * 0.45)

                    Spacer()
                }
                .ignoresSafeArea()

                // Layer 5: Content
                ScrollView(showsIndicators: false) {
                    VStack(spacing: 0) {
                        Spacer()
                            .frame(height: geo.size.height * 0.12)

                        // Branding
                        brandingSection
                            .opacity(appeared ? 1 : 0)
                            .offset(y: appeared ? 0 : -30)

                        Spacer()
                            .frame(height: 56)

                        // Form
                        formSection
                            .opacity(appeared ? 1 : 0)
                            .offset(y: appeared ? 0 : 30)

                        Spacer()
                            .frame(height: 40)

                        // Footer
                        footerSection
                            .opacity(appeared ? 1 : 0)
                    }
                    .padding(.horizontal, 32)
                }
            }
        }
        .preferredColorScheme(.dark)
        .onAppear {
            withAnimation(.spring(response: 0.8, dampingFraction: 0.8).delay(0.1)) {
                appeared = true
            }
        }
    }

    // MARK: - Branding

    private var brandingSection: some View {
        VStack(spacing: 16) {
            // Icon
            ZStack {
                Circle()
                    .fill(.green.opacity(0.1))
                    .frame(width: 80, height: 80)

                Circle()
                    .fill(.green.opacity(0.05))
                    .frame(width: 110, height: 110)

                // Chart icon
                Canvas { context, size in
                    let w = size.width
                    let h = size.height

                    let points: [CGPoint] = [
                        CGPoint(x: w * 0.12, y: h * 0.65),
                        CGPoint(x: w * 0.35, y: h * 0.45),
                        CGPoint(x: w * 0.55, y: h * 0.55),
                        CGPoint(x: w * 0.88, y: h * 0.2),
                    ]

                    // Glow
                    var glowPath = Path()
                    glowPath.move(to: points[0])
                    for p in points.dropFirst() { glowPath.addLine(to: p) }
                    context.stroke(glowPath, with: .color(.green.opacity(0.3)), lineWidth: 8)

                    // Line
                    var linePath = Path()
                    linePath.move(to: points[0])
                    for p in points.dropFirst() { linePath.addLine(to: p) }
                    context.stroke(linePath, with: .color(.green), lineWidth: 3)

                    // Dot
                    let last = points.last!
                    context.fill(
                        Path(ellipseIn: CGRect(x: last.x - 4, y: last.y - 4, width: 8, height: 8)),
                        with: .color(.white)
                    )
                }
                .frame(width: 48, height: 48)
            }

            VStack(spacing: 6) {
                Text("Vantage")
                    .font(.system(size: 38, weight: .bold, design: .default))
                    .foregroundStyle(.white)

                Text("Your edge in the market")
                    .font(.system(size: 15, weight: .regular))
                    .foregroundStyle(.white.opacity(0.4))
            }
        }
    }

    // MARK: - Form

    private var formSection: some View {
        VStack(spacing: 16) {
            VantageTextField(
                icon: "envelope",
                placeholder: "Email address",
                text: $email
            )

            VantageTextField(
                icon: "lock",
                placeholder: "Password",
                text: $password,
                isSecure: true
            )

            // Error
            if let error = authVM.errorMessage {
                HStack(spacing: 8) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 13))
                    Text(error)
                        .font(.system(size: 13, weight: .medium))
                }
                .foregroundStyle(Color(red: 1, green: 0.4, blue: 0.35))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 4)
            }

            // Sign in button
            Button {
                Task { await authVM.signIn(email: email, password: password) }
            } label: {
                ZStack {
                    if authVM.isLoading {
                        ProgressView()
                            .tint(.black)
                    } else {
                        HStack(spacing: 8) {
                            Text("Sign In")
                                .font(.system(size: 17, weight: .semibold))
                            Image(systemName: "arrow.right")
                                .font(.system(size: 14, weight: .semibold))
                        }
                        .foregroundStyle(.black)
                    }
                }
                .frame(maxWidth: .infinity)
                .frame(height: 54)
                .background(
                    RoundedRectangle(cornerRadius: 14)
                        .fill(
                            LinearGradient(
                                colors: [
                                    Color(red: 0.05, green: 0.88, blue: 0.48),
                                    Color(red: 0.0, green: 0.75, blue: 0.38)
                                ],
                                startPoint: .topLeading,
                                endPoint: .bottomTrailing
                            )
                        )
                        .shadow(color: .green.opacity(0.3), radius: 16, y: 6)
                )
            }
            .disabled(email.isEmpty || password.isEmpty || authVM.isLoading)
            .opacity(email.isEmpty || password.isEmpty ? 0.5 : 1)
            .padding(.top, 8)
        }
    }

    // MARK: - Footer

    private var footerSection: some View {
        VStack(spacing: 12) {
            Rectangle()
                .fill(.white.opacity(0.06))
                .frame(height: 1)
                .padding(.horizontal, 40)

            HStack(spacing: 4) {
                Text("Powered by")
                    .foregroundStyle(.white.opacity(0.2))
                Text("VANTAGE")
                    .foregroundStyle(.white.opacity(0.3))
                    .fontWeight(.semibold)
            }
            .font(.system(size: 11))
            .tracking(1.5)
        }
        .padding(.bottom, 20)
    }
}
