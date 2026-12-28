#!/bin/bash
# Local development build only. Requires macOS 14+, Xcode command line tools.
set -euo pipefail
cd "$(dirname "$0")"
test "$(uname -s)" = Darwin || { echo "Build this on a Mac." >&2; exit 2; }
umask 077
mkdir -p ../../qa-private
out="$(mktemp -d ../../qa-private/mac-XXXXXXXX)"
app="$out/Cove.app"
icons="$out/Cove.iconset"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$icons"
xcrun swiftc -swift-version 5 -O -target "$(uname -m)-apple-macos14.0" main.swift -o "$app/Contents/MacOS/Cove"
cat > "$out/icon.swift" <<'SWIFT'
import Cocoa
let image = NSImage(contentsOfFile:CommandLine.arguments[1])!
for size in [16,32,128,256,512] {
    for scale in [1,2] {
        let n = size * scale
        let bitmap=NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:n,pixelsHigh:n,bitsPerSample:8,samplesPerPixel:4,hasAlpha:true,isPlanar:false,colorSpaceName:.deviceRGB,bytesPerRow:0,bitsPerPixel:0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current=NSGraphicsContext(bitmapImageRep:bitmap)!
        image.draw(in:NSRect(x:0,y:0,width:CGFloat(n),height:CGFloat(n)))
        NSGraphicsContext.restoreGraphicsState()
        let filename = "icon_\(size)x\(size)" + (scale==2 ? "@2x" : "") + ".png"
        try bitmap.representation(using:.png,properties:[:])!.write(to:URL(fileURLWithPath:CommandLine.arguments[2]).appendingPathComponent(filename))
    }
}
SWIFT
xcrun swift "$out/icon.swift" ../../open-webui/static/cove-mark.svg "$icons"
iconutil -c icns "$icons" -o "$app/Contents/Resources/Cove.icns"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.cove.desktop</string>
<key>CFBundleName</key><string>Cove</string>
<key>CFBundleExecutable</key><string>Cove</string>
<key>CFBundleIconFile</key><string>Cove.icns</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST
cat > "$out/entitlements.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>com.apple.security.app-sandbox</key><true/>
<key>com.apple.security.network.client</key><true/>
<key>com.apple.security.files.user-selected.read-only</key><true/>
</dict></plist>
PLIST
plutil -lint "$app/Contents/Info.plist" "$out/entitlements.plist"
codesign --sign - --options runtime --entitlements "$out/entitlements.plist" "$app"
codesign --verify --strict "$app"
ditto -c -k --keepParent "$app" "$out/Cove-mac.zip"
shasum -a 256 "$out/Cove-mac.zip"
