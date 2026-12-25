// swift-tools-version: 6.0
// MiniSkydive native macOS companion app (clean-room Swift Package).
import Foundation
import PackageDescription

let swift5Mode: [SwiftSetting] = [.swiftLanguageMode(.v5)]

let cltFrameworks = "/Library/Developer/CommandLineTools/Library/Developer/Frameworks"
let cltUsrLib = "/Library/Developer/CommandLineTools/Library/Developer/usr/lib"
let hasCLTTesting = FileManager.default.fileExists(atPath: cltFrameworks + "/Testing.framework")

let testSwiftSettings: [SwiftSetting] = swift5Mode + (
    hasCLTTesting
        ? [.unsafeFlags(["-F", cltFrameworks, "-Xfrontend", "-disable-cross-import-overlays"])]
        : []
)
let testLinkerSettings: [LinkerSetting] = hasCLTTesting
    ? [.unsafeFlags([
        "-F", cltFrameworks,
        "-Xlinker", "-rpath", "-Xlinker", cltFrameworks,
        "-Xlinker", "-rpath", "-Xlinker", cltUsrLib,
    ])]
    : []

let package = Package(
    name: "MiniSkydive",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "MiniSkydiveKit", targets: ["MiniSkydiveKit"]),
        .executable(name: "MiniSkydiveApp", targets: ["MiniSkydiveApp"]),
    ],
    targets: [
        .target(
            name: "MiniSkydiveKit",
            swiftSettings: swift5Mode,
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("Carbon"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("CoreText"),
                .linkedFramework("CoreVideo"),
                .linkedFramework("Metal"),
                .linkedFramework("MetalKit"),
                .linkedFramework("NaturalLanguage"),
                .linkedFramework("QuartzCore"),
                .linkedFramework("ScreenCaptureKit"),
            ]
        ),
        .executableTarget(
            name: "MiniSkydiveApp",
            dependencies: ["MiniSkydiveKit"],
            swiftSettings: swift5Mode,
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("Carbon"),
                .linkedFramework("Security"),
            ]
        ),
        .testTarget(
            name: "MiniSkydiveTests",
            dependencies: ["MiniSkydiveKit"],
            swiftSettings: testSwiftSettings,
            linkerSettings: testLinkerSettings
        ),
    ]
)
