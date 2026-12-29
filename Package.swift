// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "JollyDrive",
    platforms: [
        .iOS(.v17),
        .macOS(.v14),
    ],
    products: [
        .library(
            name: "JollyDrive",
            targets: ["JollyDrive"]
        ),
    ],
    targets: [
        .target(
            name: "JollyDrive",
            path: "ios/JollyDrive/Sources/JollyDrive"
        ),
        .testTarget(
            name: "JollyDriveTests",
            dependencies: ["JollyDrive"],
            path: "ios/JollyDrive/Tests/JollyDriveTests"
        ),
    ]
)
